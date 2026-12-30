# tests/test_ridan_prices.py
"""Ридан в подборе, коммерческом расчёте и экспортах спецификации."""

from decimal import Decimal as D

import pytest
from openpyxl import load_workbook

from app.domain import currency
from app.domain.pricing import estimate
from app.domain.specification_onec import compact, enrich
from app.domain.specification_prices import choose_price
from app.domain.specification_review import initial, make_registry, merge_document
from app.infrastructure.specification_io import export
from tests.test_ldrf_prices import document
from tests.test_specification_commercial import CONTEXT, DAY, line, rule, seller

SNAPSHOT = dict(day=DAY.isoformat(), rates={"EUR": dict(unit="100", effective="2026-12-08")})


def sample(*, iso="EUR", original="у.е.", factor="1.05", unit="шт.", status="numeric", **updates):
    terms = dict(
        ridan=True,
        retail_only=True,
        code="061F6170R",
        price_date="2026-12-01",
        url="https://ridan.ru/prices/sample.zip",
        filename="sample.zip",
        file="Контроль.xlsx",
        sheet="Прайс",
        cell="B104",
        page=7,
        pack="10",
        unit=unit,
        unconfirmed_price_unit=not unit,
        original_currency=original,
        price_kind=status,
        rate_condition="Курс ЦБ на день оплаты +5%" if factor else None,
        rate_factor=factor,
        discount="A50",
        availability="Спецзаказ",
    )
    if iso is None:
        terms["source_currency"] = original
    amount = D("30.6098") if status == "numeric" else None
    item = seller(
        "Ридан",
        product_id="a",
        source_id="ridan",
        source_kind="xlsx",
        source_terms=terms,
        supplier_article=terms["code"],
        original_name="Реле давления",
        price_unit=unit,
        price_quantity=D("1") if unit else None,
        pack_quantity=D(10),
        currency=iso,
        price_status=status,
        listed_price=amount,
        retail_price=None,
        price_with_vat=amount,
        price_without_vat=D("25.09") if amount else None,
    )
    return item | updates


def test_ridan_cbr_valuation_and_export(tmp_path):
    source = sample()
    item = currency.evaluate(source, DAY, SNAPSHOT)
    assert source["currency"] == "EUR" and source["price_with_vat"] == D("30.6098")
    assert item["currency"] == "RUB" and item["price_with_vat"] == D("3214.03")
    assert item["price_without_vat"] == D("2634.45")
    fx = item["source_terms"]["valuation"]
    assert fx["original"] == "30.6098" and fx["coefficient"] == "1.05"
    assert fx["effective"] == "2026-12-08" and fx["original_currency"] == "у.е."
    assert currency.evaluate(item, DAY, None) == item
    assert choose_price(line(), [item], {}, CONTEXT) is None
    purchase = estimate(D(2), "шт.", item, CONTEXT, [])
    assert purchase["goods_total"] is purchase["purchase_quantity"] is None
    assert any("Спецзаказ" in note for note in purchase["missing"])
    assert document(item, budget=False)["items"][0]["pricing"]["total"] is None
    doc = document(item)
    saved = merge_document(doc, make_registry(doc, [2]), initial())
    price = compact(enrich(saved))["items"][0]["pricing"]
    assert price["total"] == "6428.06" and price["status"] == "reference"
    assert not price["order_allowed"] and price["discount_percent"] is None
    [candidate] = price["offers"]
    assert not candidate["order_allowed"] and candidate["price_date"] == "2026-12-01"
    assert candidate["source_url"] == source["source_terms"]["url"]
    target = tmp_path / "result.xlsx"
    export(tmp_path / "input.json", saved, [2], target)
    book = load_workbook(target)
    try:
        assert book.active["I2"].value == 3214.03
        note = book.active["I2"].comment.text
        for expected in [
            "Ридан",
            "061F6170R",
            "2026-12-01",
            "30.6098 у.е.",
            "1.05",
            "Спецзаказ",
            "A50",
            "скидка не подтверждена",
            "Контроль.xlsx",
            "B104",
            "с НДС",
            "упаковке — 10",
        ]:
            assert expected in note
    finally:
        book.close()


@pytest.mark.parametrize(
    ("iso", "original", "factor", "expected"),
    [
        ("EUR", "EUR", None, "3060.98"),
        ("RUB", "у.е.", "1.05", "30.6098"),
        ("RUB", "RUB", None, "30.6098"),
    ],
)
def test_direct_rub_or_euro_and_tax_columns(iso, original, factor, expected):
    item = currency.evaluate(sample(iso=iso, original=original, factor=factor), DAY, SNAPSHOT)
    assert item["listed_price"] == D(expected)
    offer = item | {"technical_match": {"pricing_eligibility": "reference_only"}}
    result = choose_price(
        line(), [offer], {"Ридан": [rule(50)]}, CONTEXT | {"tax_comparison_mode": "without_vat"}
    )
    assert result["total"] == ("2509.00" if iso == "EUR" else "25.09")
    assert result["discount_percent"] is None and not result["discount_rule_ids"]
    assert not result["order_allowed"]


@pytest.mark.parametrize(
    ("source", "snapshot", "message"),
    [
        (sample(iso=None), SNAPSHOT, "валюту"),
        (sample(factor=None), SNAPSHOT, "валюту"),
        (sample(unit=None), SNAPSHOT, "единицу"),
        (sample(price_quantity=None), SNAPSHOT, "единицу"),
        (sample(), None, "курса"),
        (sample(status="conflict"), SNAPSHOT, "уточнения"),
        (sample(status="on_request"), SNAPSHOT, "по запросу"),
        (
            sample(iso="RUB", price_without_vat=None, price_with_vat=None, vat_mode="unknown"),
            SNAPSHOT,
            "Налоговые условия",
        ),
    ],
)
def test_only_original_when_conditions_are_unknown(source, snapshot, message):
    item = currency.evaluate(source, DAY, snapshot)
    doc = document(item)
    saved = merge_document(doc, make_registry(doc, [2]), initial())
    price = compact(enrich(saved))["items"][0]["pricing"]
    [candidate] = price["offers"]
    assert price["total"] is None and not candidate["order_allowed"]
    assert message in candidate["calculation_error"]
    if source["price_status"] == "numeric":
        assert candidate["raw_price"]
    else:
        assert not candidate["raw_price"]
    offer = item | {"technical_match": {"pricing_eligibility": "reference_only"}}
    fixed = rule(1, discount_type="fixed_price", currency="RUB", agreement_date=DAY)
    assert choose_price(line(), [offer], {"Ридан": [fixed]}, CONTEXT) is None
