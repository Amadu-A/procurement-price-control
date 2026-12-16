# tests/test_specification_online.py
"""Публичные предложения и сохранение приоритета ручного решения."""

import asyncio
import threading
import time
from collections import Counter
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.application.source_ports import SourceAccessError
from app.application.specification_online import OnlinePricing
from app.domain.specification_online import cancel, comparison, now, record, schedule
from app.domain.specification_quantities import PriceUnavailable
from app.domain.specification_recalculation import propose, targets
from app.domain.specification_review import EMPTY, InvalidSelection, current, initial, present
from app.domain.specification_seller import check_product, queries, quote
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
    q = queries(data)
    assert q[0] == "купить " + data["name"] and "MP-12" in q[1]
    assert "Россия" not in q[-1] and "MP-12" not in q[-1]
    assert not queries(source(name="Объект Лаборатория, адрес ул. Ленина"))
    with pytest.raises(SourceAccessError):
        public_link("https://user:test@store.example/p")
    with pytest.raises(SourceAccessError):
        public_link(URL + "?token=abc")
    assert public_link("http:///go/v1/test", "brave") == "https://search.brave.com/go/v1/test"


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
    assert present(row, draft)["selected_source"] == "web"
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
    online = OnlinePricing(None, None, client, None, settings)
    client.search = AsyncMock(side_effect=SourceAccessError("Сбой"))
    assert (await online.process(JOB, source(), REGION))["status"] == "error"
    client.search = AsyncMock(return_value=dict(results=[dict(url=URL)], errors=[]))
    card = page("85 ₽/шт")
    client.page = AsyncMock(return_value=card)
    result = await online.process(JOB, source(), REGION)
    assert (
        result["choices"][0]["total"] == "4080.00"
        and client.page.await_count == 1
        and client.search.await_count == 2
    )
    assert not card["conflicts"]
    cache = client.path("page", REGION, URL)
    client.put(cache, card, 24)
    assert client.get(cache)["name"] == NAME and not client.get(client.path("page", "Омск", URL))
    assert Counter(result["metrics"])["vlm"] == 0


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


async def test_batch_isolated_quantities_and_failures(settings, tmp_path):
    client = OnlineClient(settings, Storage(tmp_path))
    online = OnlinePricing(None, None, client, None, settings)
    client.search = AsyncMock(return_value=dict(results=[dict(url=URL)], errors=[]))
    client.page = AsyncMock(return_value=page("85 ₽/шт"))
    rows = (source(), source(row_id="1", quantity="2"))
    a, b = await asyncio.gather(*(online.process(JOB, row, REGION, "run") for row in rows))
    assert a["choices"][0]["total"] == "4080.00"
    assert b["choices"][0]["total"] == "170.00"
    assert client.search.await_count == 2
    assert a["metrics"]["shared_queries"] + b["metrics"]["shared_queries"] == 2
    client.search = AsyncMock(side_effect=SourceAccessError("Недоступен"))
    assert (await online.process(JOB, source(), REGION, "retry"))["status"] == "error"
    assert client.search.await_count == 1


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
