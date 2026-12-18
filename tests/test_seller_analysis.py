# tests/test_seller_analysis.py
"""Изоляция режима без предложений, полный охват выдачи и доказательства локальной модели."""

from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.application.kimi_cards import verify
from app.application.seller_analysis import SellerAnalysis
from app.domain.catalog import fingerprint
from app.domain.seller_evidence import enrich_card, verified_values
from app.domain.specification_online import has_local_offer, schedule
from app.domain.specification_review import initial
from app.infrastructure.database.specification_jobs import compatible_request
from app.infrastructure.kimi import KimiClient, _parse_basic, _parse_search
from app.kimi_local import restricted
from app.presentation.specification_pricing_api import Options
from tests.test_kimi import OFFER, response
from tests.test_kimi_cards import JOB, ROW, URL, check, page
from tests.test_specification_online import REGION, source


def basket():
    rows = [source(row_id=str(i)) for i in range(4)]
    rows[0]["automatic"].update(product_id="P", total="130")
    rows[1]["nearest"] = dict(product_name="Товар без тарифа", selectable=False)
    rows[2]["choices"] = [dict(product_name="Ориентир", pricing_eligibility="reference_only")]
    rows[3]["nearest"] = dict(reason="Цена не найдена")
    return rows


def test_visible_cards_only_and_single_exception():
    rows = basket()
    state = initial()
    state["updates"]["2"] = dict(source="manual", price={})
    assert [has_local_offer(row, state) for row in rows] == [True, True, True, False]
    rows[3].update(
        choices=[{}, dict(product_id="external", source_type="web")],
        nearest={"product_name": "Цена не найдена"},
    )
    schedule(rows, state, "no_local_offers", REGION)
    assert list(state["web"]["todo"]) == ["3"] and state["web"]["skipped"] == 3
    schedule(rows, state, "all", REGION)
    assert state["web"]["total"] == 4
    schedule(rows, state, "no_local_offers", REGION, "1")
    assert list(state["web"]["todo"]) == ["1"]
    schedule(rows[:3], state, "no_local_offers", REGION)
    assert state["web"]["status"] == "completed" and not state.get("kimi_usage")
    rows[3]["local_error"] = True
    schedule(rows, state, "no_local_offers", REGION)
    assert state["web"]["status"] == "paused" and state["web"]["row_ids"] == ["3"]


def test_form_and_machine_modes(settings):
    a = Options(web=True, web_mode="no_local_offers")
    filtered = a.effective(settings, machine=False)
    default = a.effective(settings, machine=True)
    assert filtered["web_mode"] == "no_local_offers" and default["web_mode"] == "all"
    assert not compatible_request(default, filtered, "f", "d", fingerprint(["f", "d", default]))
    assert Options(web_mode="no_local_offers").effective(
        settings, machine=False
    ) == Options().effective(settings, machine=False)


def test_all_paid_sources_survive_missing_json():
    data = response(OFFER)
    sources = [dict(url=f"{URL}?pack={i}", title=f"Вариант {i}") for i in range(9)]
    data["output"][-1]["action"]["sources"] = sources
    data["output"].pop(1)
    result = _parse_search(data)
    assert result["generation_error"] == "no_message" and len(result["offers"]) == 9
    basic = _parse_basic(
        dict(search_results=[*sources, dict(url=sources[0]["url"] + "&utm_source=a")])
    )
    assert len(basic["offers"]) == 9 and len(basic["offers"][0]["origins"]) == 2


def test_lowest_valid_tariff_last():
    urls = [URL + f"?seller={i}" for i in range(7)]
    cards = [
        page(f"{price} ₽/шт. с НДС", url=u)
        for price, u in zip([230, 235, 290, 300, 340, 380, 112], urls, strict=True)
    ]
    result, report, calls = check(cards, [dict(url=u) for u in urls])
    assert calls == 7 and len(report["pages"]) == 7 and len(result) == 3
    assert result[0]["total"] == "1120.00" and result[0]["source_url"] == urls[-1]
    assert not any(v["order_allowed"] for v in result)


def test_marked_tariffs_compare_by_basis():
    card = page()
    card["tariffs"].append(dict(card["tariffs"][0], amount="1900", basis="10"))
    result = check([card], [dict(url=URL)])[0]
    assert len(result) == 2 and result[0]["total"] == "1900.00"
    assert result[0]["raw_unit"] == "10 шт."


@pytest.mark.parametrize(
    "line",
    ["Остаток 1 636 шт. Цена 123 ₽", "Доставка 123 ₽/шт.", "Итого 123 ₽/шт.", "от 123 ₽/шт."],
)
def test_stock_or_conditional_price_never_proves_rate(line):
    card = page("123 ₽")
    card["blocks"] = {"body0": line}
    facts = [
        dict(id="body0", quote=line, field=k, value=v)
        for k, v in (("unit", "шт."), ("currency", "₽"), ("price", "123"), ("price", "124"))
    ]
    valid = verified_values(dict(facts=facts + [dict(facts[0], id="missing")]), card["blocks"])
    assert len(valid) == 3
    assert not enrich_card(card, [dict(facts=valid)])["tariffs"][0]["unit"]


def test_local_quote_must_be_contiguous_and_match_seller():
    card = page("123 ₽")
    line = "Цена 123 ₽/шт."
    card["blocks"] = {"body0": line}
    facts = [
        dict(id="body0", quote=line, field=k, value=v)
        for k, v in (("unit", "шт."), ("currency", "₽"), ("price", "123"))
    ]
    valid = verified_values(dict(facts=facts), card["blocks"])
    assert enrich_card(card, [dict(facts=valid)])["tariffs"][0]["unit"] == "шт."
    card["tariffs"][0]["amount"] = "124"
    assert enrich_card(card, [dict(facts=valid)])["conflicts"]
    assert verified_values(dict(facts=facts), {"body0": "Цена 123 ₽"}) == []


async def test_failure_does_not_remove_parser_proof():
    model = SimpleNamespace(seller_analysis=AsyncMock(side_effect=TimeoutError()))
    stats = dict(metrics=Counter(), errors=[], pages=[])
    client = SimpleNamespace(page=AsyncMock(return_value=page()))
    values = await verify(
        client, JOB, ROW, REGION, [dict(url=URL)], stats, analysis=SellerAnalysis(model)
    )
    assert values[0]["total"] == "2230.00"
    assert model.seller_analysis.await_count == 2
    assert stats["pages"][0]["screening"]["kind"] == "uncertain"


async def test_experiment_denies_even_balance(monkeypatch):
    monkeypatch.delenv("MOONSHOT_API_KEY", raising=False)
    counts = Counter()
    with pytest.raises(AssertionError), restricted(None, counts):
        KimiClient(None)
    assert counts["blocked"] == 1
    with pytest.raises(AssertionError), restricted(None, counts):
        async with httpx.AsyncClient(trust_env=False) as http:
            await http.get("https://api.moonshot.ai/v1/users/me/balance")
    assert counts["blocked"] == 2 and counts["kimi_requests"] == 1
