# tests/test_metallservis_prices.py
"""Цены одного исполнения и выбор тарифа МЕТАЛЛСЕРВИСА в штатном реестре."""

import json
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from app.domain.pricing import estimate
from app.domain.specification_prices import choose_price
from app.domain.specification_recalculation import propose, recalculate
from app.domain.specification_review import EMPTY, InvalidSelection, initial, make_registry, present
from app.domain.specification_variants import compare
from app.presentation.specification_pricing_api import Selection

CTX = dict(
    date=date(2026, 12, 30), tax_comparison_mode="estimate", comparison_currency="RUB", budget=True
)
ROW = dict(row_id="0", name="Сталь", quantity="2", unit="т")


def offer(*prices, unit="т", **terms):
    amount = Decimal(prices[0]) if len(prices) == 1 else None
    return dict(
        product_id="p",
        supplier_id="s",
        supplier_name="МЕТАЛЛСЕРВИС",
        original_name="Сталь",
        offer_id=str(uuid4()),
        offer_version_id="v",
        price_date=CTX["date"],
        price_status="numeric" if amount else "missing",
        price_with_vat=amount,
        listed_price=amount,
        currency="RUB",
        vat_mode="included",
        price_unit="шт" if unit == "тыс.шт" else unit,
        price_quantity=1000 if unit == "тыс.шт" else 1,
        source_terms=dict(
            metallservis=True,
            label="Толщина 2 мм",
            unit=unit,
            prices=list(prices),
            filename="steel.xls",
            occurrences=[dict(price=p, price_address=f"D{i}") for i, p in enumerate(prices, 12)],
            **terms,
        ),
    )


def test_price_conditions():
    def price(o, unit="т", quantity="2"):
        return choose_price(dict(ROW, unit=unit, quantity=quantity), [o], {}, CTX)

    assert price(offer("58090", unit="теор.т")) is None
    assert price(offer("58090", unit="теор.т"), "теор.т")["total"] == "116180.00"
    thousand = price(offer("1125", unit="тыс.шт"), "шт")
    assert thousand["total"] == "2.25" and thousand["raw_price"] == "1125"
    assert thousand["actual_quantity"] == "2" and thousand["vat_basis"] == "with_vat"
    assert thousand["discount_percent"] is None and thousand["vat_rate"] is None
    assert price(offer("1125", unit="тыс.шт"), "тыс.шт")["total"] == "2250.00"
    assert price(offer("500", threshold_t="5")) is None
    assert price(offer("500", threshold_t="5"), quantity="5")["total"] == "2500.00"
    beam = offer("500", unit="теор.т", threshold_t="5")
    assert price(beam, "теор.т", quantity="5")["total"] == "2500.00"
    assert price(beam, "т", quantity="5") is None
    assert price(beam, "теор.т", quantity="4") is None
    assert price(offer("500", check_size=True)) is None
    assert price(offer("500", defective=True)) is None
    assert price(offer("0")) is None
    assert price(offer()) is None
    assert price(offer("55990", "58990", "59990")) is None


def test_plan_and_specification_agree():
    def cost(o, quantity="2", unit="т"):
        return estimate(Decimal(quantity), unit, o, CTX, [])["goods_total"]

    assert cost(offer("1125", unit="тыс.шт"), unit="шт") == Decimal("2.25")
    assert cost(offer("500", threshold_t="5"), "5") == 2500
    assert cost(offer("500", threshold_t="5")) is None
    assert cost(offer("500", unit="теор.т")) is None
    assert cost(offer("500", "700")) is None
    assert cost(offer("0")) is None
    assert cost(offer("500", defective=True)) is None


def registry(o):
    price = dict(
        EMPTY, warnings=[], match_status="exact", status="no_price", reason="", discount_rule_ids=[]
    )
    check = dict(id=o["offer_id"], accepted=True, match_status="exact")
    compare(ROW, {}, price, [("p", check)], {"p": [o]}, [o], {}, CTX, "https://test.local")
    return make_registry(
        {"items": [dict(pricing=price, Caption="Сталь", Quantity=2, Units="т")]}, [2]
    )


def test_choose_and_approve():
    o = offer("58990", "55990", "59990")
    rows = registry(o)
    state = initial()
    view = present(rows[0], state)
    v = view["choices"][0]
    assert not view["priced"] and "Толщина 2 мм" in v["search_note"]
    assert [r["amount"] for r in v["tariff_options"]] == ["55990", "58990", "59990"]
    assert v["tariff_options"][1]["basis"] == "steel.xls!D12"
    request = dict(row_id="0", action="select", offer_id=o["offer_id"], revision=0)
    for wrong in (None, "0" * 64):
        with pytest.raises(InvalidSelection):
            propose(rows, state, dict(request, tariff_id=wrong))
    for rate in reversed(v["tariff_options"]):
        cmd = Selection(**request, tariff_id=rate["id"]).model_dump(mode="json")
        draft, _ = propose(rows, state, cmd)
        _, alerts = recalculate(rows, state, draft, cmd, {"p": [o]}, {}, CTX)
        assert not alerts
        state = json.loads(json.dumps(draft))
        chosen = present(rows[0], state)
        assert chosen["manual_reference"] and not chosen["order_allowed"]
        assert not chosen["choices"][0]["calculation_error"]
        assert chosen["choices"][0]["total"] == rate["total"]
        assert chosen["choices"][0]["raw_price"] == rate["amount"]
        assert chosen["choices"][0]["selectable"]
    cmd = dict(action="approve")
    draft, _ = propose(rows, state, cmd)
    assert not recalculate(rows, state, draft, cmd, {"p": [o]}, {}, CTX)[1]
    with pytest.raises(InvalidSelection):
        recalculate(rows, state, draft, cmd, {"p": [dict(o, offer_version_id="new")]}, {}, CTX)


@pytest.mark.parametrize(
    "o",
    [
        offer("500", "700", threshold_t="5"),
        offer("500", check_size=True),
        offer("0"),
        offer("500", unit="теор.т"),
    ],
)
def test_no_manual_bypass(o):
    rows = registry(o)
    state = initial()
    v = present(rows[0], state)["choices"][0]
    assert not v["selectable"] and not v["total"]
    for r in v["tariff_options"]:
        with pytest.raises(InvalidSelection):
            propose(
                rows,
                state,
                dict(action="select", row_id="0", offer_id=o["offer_id"], tariff_id=r["id"]),
            )
