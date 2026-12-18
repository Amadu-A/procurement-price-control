# tests/test_specification_online.py
"""Публичные предложения и сохранение приоритета ручного решения."""

import asyncio
import threading
import time
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.application.source_ports import SourceAccessError
from app.application.specification_online import OnlinePricing, cache_key, inputs
from app.domain.specification_online import cancel, comparison, now, record, schedule
from app.domain.specification_quantities import PriceUnavailable
from app.domain.specification_recalculation import propose, targets
from app.domain.specification_review import EMPTY, InvalidSelection, current, initial, present
from app.domain.specification_seller import check_product, quote
from app.infrastructure.seller_pages import parse
from app.infrastructure.specification_web import OnlineClient, public_link
from app.infrastructure.storage import Storage

NAME = "Гайка шестигранная M6"
URL = "https://store.example/item"
JOB = dict(id=uuid4(), parameters={})
REGION = "Москва"


def source(**kwargs):
    return (
        dict(
            name=NAME,
            quantity="48",
            unit="шт.",
            brand="",
            article="",
            note="",
            row_id="0",
            excel_row=2,
            choices=[],
            automatic=EMPTY
            | dict(
                mapper_conflicts=[],
                warnings=[],
                status="not_found",
                match_status="insufficient",
                pricing_eligibility="excluded",
                order_allowed=False,
                requires_confirmation=True,
                reason="",
            ),
        )
        | kwargs
    )


def page(text):
    return parse(
        f'<html><main><h1>{NAME}</h1><del>150 ₽</del><div class="price">{text}</div><p class="stock">В наличии</p></main></html>',
        URL,
        now(),
    )


def value(text, region=REGION):
    c = page(text)
    c["region"] = region
    return quote(JOB, source(), c, c["tariffs"][0], REGION, check_product(source(), c))


def test_basis():
    a = value("85 ₽/шт с НДС")
    b = value("3 600 ₽ за упаковку 50 шт. с НДС")
    c = value("6 800 ₽ за упаковку 100 шт. с НДС")
    assert a["total"] == "4080.00" and b["total"] == "3600.00" and b["excess_quantity"] == "2"
    assert comparison(a, b)["difference"] == "480.00" and comparison(a, b)["winner"] == "web"
    assert comparison(a, c)["winner"] == "local" and comparison(a, a)["status"] == "equal"
    assert comparison(a, value("79 ₽ / шт."))["status"] == "incomparable"
    assert comparison(a, None)["winner"] is None
    assert value("8500 руб. за 100 шт.")["total"] == "4080.00"
    with pytest.raises(PriceUnavailable):
        value("от 300 ₽/шт.")
    with pytest.raises(PriceUnavailable):
        value("300 ₽ за упаковку")
    with pytest.raises(PriceUnavailable):
        value("300 ₽/шт. нет в наличии")
    assert not c["order_allowed"] and c["product_card_url"] is None


def test_queries():
    data = source(name="Кабель ППГнг(A)-HF 5х1,5 Россия", article="MP-12", brand="Россия")
    payload = inputs(data, REGION)
    assert payload == dict(
        name=data["name"], article="MP-12", brand="Россия", unit="шт.", quantity="48", region=REGION
    )
    assert inputs(source(**dict(data, quantity="1", note="закрытые сведения")), REGION) == dict(
        payload, quantity="1"
    )
    assert cache_key("1c", "test", payload) != cache_key("operator", "test", payload)
    assert cache_key("1c", "test", payload) != cache_key(
        "1c", "test", dict(payload, name=payload["name"] + "-1")
    )
    with pytest.raises(SourceAccessError):
        public_link("https://user:test@store.example/p")
    with pytest.raises(SourceAccessError):
        public_link(URL + "?token=abc")
    with pytest.raises(SourceAccessError):
        public_link("http:///go/v1/test")


def test_revisions():
    row = source()
    offer = value("85 ₽/шт.", None)
    state = initial()
    schedule([row], state, "all", REGION)
    task = state["web"]["todo"]["0"]
    draft, _ = propose([row], state, dict(row_id="0", action="clear"))
    assert record(
        draft, "0", task, dict(choices=[offer], metrics={}, reason="", status="found"), "r"
    )
    assert current(row, draft)["source"] == "cleared"
    draft, _ = propose([row], draft, dict(row_id="0", action="reset"))
    assert not current(row, draft)["price"]["total"]
    draft["budget"] = True
    assert present(row, draft)["selected_source"] is None
    draft, _ = propose([row], draft, dict(row_id="0", action="select", offer_id=offer["offer_id"]))
    assert not targets([row], draft, set(), dict(action="approve"), None)
    with pytest.raises(InvalidSelection):
        propose(
            [source(row_id="1")],
            draft,
            dict(row_id="1", action="select", offer_id=offer["offer_id"]),
        )
    cancel(draft)
    assert not record(draft, "0", task, {}, "r")


async def test_worker(settings, tmp_path):
    client = OnlineClient(settings, Storage(tmp_path))
    card = page("85 ₽/шт")
    client.page = AsyncMock(return_value=card)
    provider = SimpleNamespace(
        search=AsyncMock(
            return_value=dict(
                offers=[
                    dict(
                        url=URL,
                        price="85",
                        product_name=NAME,
                        supplier="Продавец",
                        unit="шт",
                        currency="RUB",
                        differences=[],
                    )
                ],
                metrics={"requests": 1},
                errors=[],
            )
        )
    )
    online = OnlinePricing(None, None, client, provider, settings)
    rows = [source(), source(row_id="1", quantity="2")]
    state = initial()
    schedule(rows, state, "all", REGION)
    groups = online.groups(dict(JOB, actor="1c"), rows, state["web"])
    assert len(groups) == 1
    assert groups[0]["payload"]["quantity"] == "48 или 2"
    group = dict(groups[0], cached=None, path=client.path("kimi", "example"), unsafe=False)
    reports, metrics, failure = await online.process(JOB, rows, group)
    assert failure is None and metrics["requests"] == 1 and provider.search.await_count == 1
    assert reports["0"]["choices"][0]["total"] == "4080.00"
    assert reports["1"]["choices"][0]["total"] == "170.00"
    assert reports["1"]["metrics"]["shared_queries"] == 1
    assert client.get(group["path"])["offers"]
    assert not card["conflicts"]
    cache = client.path("page", REGION, URL)
    client.put(cache, card, 24)
    assert client.get(cache)["name"] == NAME and not client.get(client.path("page", "Омск", URL))
    assert "vlm" not in metrics


def test_product_scope():
    body = '<main><script type="application/ld+json">{"@type":"Product","name":"Гайка шестигранная M6","offers":{"@type":"Offer","price":"85","priceCurrency":"RUB","unitCode":"C62"}}</script><section class="related"><p class="price">50 ₽</p></section></main>'
    c = parse(body, URL, now())
    assert c["tariffs"][0]["amount"] == "85" and not c["conflicts"]
    assert parse(body.replace("related", "buy"), URL, now())["conflicts"]


def test_main_offer_ignores_adjacent_price_and_expired_special():
    html = '<main><h1>Гайка шестигранная M6</h1><table><tr><td class="price">134,07 ₽</td><td>шт.</td></tr></table><aside class="analogs"><span class="price">82 ₽</span></aside><p class="strikethrough price">380 ₽</p></main>'
    c = parse(html, URL, now())
    assert (
        not c["conflicts"]
        and c["tariffs"][0]["unit"] == "шт."
        and c["tariffs"][0]["amount"] == "134.07"
    )
    assert public_link(URL + "?color=white&srsltid=z") == URL + "?color=white"


async def test_page_limits(settings, tmp_path, monkeypatch):
    cfg = settings.model_copy(update={"spec_web_pages": 8, "spec_web_per_domain": 1})
    client = OnlineClient(cfg, Storage(tmp_path))
    gate = threading.Lock()
    busy = Counter()
    marks = Counter()
    metrics = Counter()

    def load(url, settings, render):
        host = url.split("/")[2]
        with gate:
            busy[host] += 1
            marks["domain"] = max(marks["domain"], busy[host])
            marks["all"] = max(marks["all"], sum(busy.values()))
        time.sleep(0.03)
        with gate:
            busy[host] -= 1
        if url.endswith("/failed"):
            raise SourceAccessError("Ошибка страницы")
        return dict(body="<main><h1>Товар</h1></main>", final=url, digest="1", rendered=False)

    monkeypatch.setattr("app.infrastructure.specification_web.load_page", load)
    urls = [f"https://s{i}.example/{j}" for i in range(10) for j in range(2)]
    await asyncio.gather(*(client.page(u, REGION, metrics) for u in [*urls, *urls]))
    assert 1 < marks["all"] <= 8 and marks["domain"] == 1
    assert metrics["sites"] == metrics["page_hits"] == len(urls)
    for _ in range(2):
        with pytest.raises(SourceAccessError):
            await client.page(URL + "/failed", REGION, metrics)
    assert metrics["sites"] == len(urls) + 2


def test_legacy_pdf_filtered_on_read_without_changing_approved_history():
    from app.domain.specification_online import websites

    row = source()
    v = value("85 ₽/шт.", None)
    pdf = dict(v, source_url=URL + ".pdf?id=1", web_offer_url=URL + ".pdf?id=1")
    other = dict(v, product_name="Карточка продавца")
    state = dict(initial(), online={"0": {"choices": [pdf, other, v]}})
    assert websites(row, state) == [v] and len(present(row, state)["web_choices"]) == 1
    state["status"] = "approved"
    assert websites(row, state) == [pdf, other, v]
    state["display_version"] = 1
    assert websites(row, state) == [v] and len(state["online"]["0"]["choices"]) == 3


def test_no_local_excludes_concrete_nearest_but_not_empty_or_withdrawn():
    rows = [source(row_id=str(i)) for i in range(4)]
    rows[0]["nearest"] = dict(product_id="P")
    rows[1]["choices"] = [dict(product_name="Без цены", offer_id="stub")]
    rows[2]["choices"] = [dict(product_name=NAME, refresh_status="withdrawn")]
    rows[3]["choices"] = [dict(product_name=NAME, selectable=False, manual_only=True)]
    state = initial()
    schedule(rows, state, "no_local_offers", REGION)
    assert state["web"]["row_ids"] == ["1", "2"]
    assert state["web"]["reasons"]["0"] == "local_offer"
    rows[2]["local_error"] = True
    schedule(rows, state, "all", REGION)
    assert state["web"]["status"] == "paused"
    schedule(rows, state, "no_local_offers", REGION, "2")
    assert state["web"]["status"] == "running" and state["web"]["row_ids"] == ["2"]


@pytest.mark.parametrize("remembered", [False, True])
def test_pinned_web_choice_preserves_four_other_offers(remembered):
    from app.domain.specification_online import pinned_choices

    base = value("85 ₽/шт.", None)
    offers = [dict(base, offer_id=str(i), web_offer_url=f"{URL}?i={i}") for i in range(6)]
    chosen = offers[4]
    state = initial() | {"online": {"0": {"choices": offers[:5]}}}
    if remembered:
        state["sides"] = {"0": {"web": chosen["offer_id"]}}
    else:
        state["updates"]["0"] = dict(price=chosen, source="manual")
    for incoming in (offers[:5], [*offers[:4], offers[5]]):
        assert pinned_choices(state, "0", incoming) == [chosen, *offers[:4]]
    assert pinned_choices(state, "0", [chosen]) == [chosen]
