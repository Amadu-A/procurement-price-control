# tests/test_pricing.py
"""Проверки количества, денежных правил и коммерческих ограничений."""

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from app.application.procurement import calculate
from app.domain.pricing import commercial_quantity, estimate


@pytest.fixture
def context():
    return {
        "date": date(2026, 12, 4),
        "organization_guid": uuid4(),
        "project_code": "P-1",
        "comparison_currency": "RUB",
        "tax_comparison_mode": "with_vat",
        "rates": {},
    }


@pytest.fixture
def offer():
    return {
        "price_with_vat": Decimal("1000"),
        "price_unit": "упак.",
        "price_quantity": Decimal(100),
        "product_unit": "шт.",
        "pack_quantity": Decimal(100),
        "currency": "RUB",
        "payment_terms": "Отсрочка",
        "discount_included": False,
        "available_quantity": Decimal(1000),
    }


@pytest.mark.parametrize(
    ("pack", "price", "purchase", "result"),
    [
        (100, 1000, 200, 2000),
        (20, 240, 120, 1440),
    ],
)
def test_pilot_packaging(context, offer, pack, price, purchase, result):
    line = estimate(
        Decimal(120),
        "шт.",
        {
            **offer,
            "pack_quantity": Decimal(pack),
            "price_quantity": Decimal(pack),
            "price_with_vat": Decimal(price),
        },
        context,
        [],
    )
    assert line["purchase_quantity"] == purchase
    assert line["excess_quantity"] == purchase - 120
    assert line["goods_total"] == result


def test_corporate_quote_is_separate_from_catalog_and_vat(context, offer):
    from datetime import UTC, datetime

    base = {
        **offer,
        "source_kind": "openapi",
        "listed_price": Decimal("4080"),
        "wholesale_price": Decimal("3500"),
        "region_id": "Москва",
        "quote_region": "Москва",
        "quote_seen": datetime.now(UTC),
        "quote_currency_confirmed": True,
        "price_unit": "шт.",
        "price_quantity": 1,
    }
    result = estimate(Decimal(1), "шт.", base, context, [])
    assert result["source_price"] == 3500
    assert result["price_basis"] is None and result["discount_rule_ids"] == []
    assert "Цена на выбранной налоговой базе не подтверждена" in result["missing"]
    unmatched = estimate(Decimal(1), "шт.", {**base, "quote_region": "Другой"}, context, [])
    assert unmatched["goods_total"] is None
    assert "Договорная оптовая цена для региона не подтверждена" in unmatched["missing"]


def test_minimum_and_multiples_are_combined():
    assert commercial_quantity(
        Decimal("1.25"),
        {
            "minimum_order_quantity": Decimal("1.5"),
            "pack_quantity": Decimal(".8"),
            "order_increment": Decimal(".3"),
        },
    ) == Decimal("2.4")


def test_partial_estimate_does_not_invent_vat_and_fx(context, offer):
    partial = estimate(
        Decimal(100),
        "м",
        {
            **offer,
            "price_with_vat": None,
            "listed_price": Decimal(1000),
            "currency": "USD",
        },
        context,
        [],
    )
    assert partial["source_price"] == 1000
    assert partial["goods_total"] is partial["unit_price"] is None
    assert any("пересчёт" in reason for reason in partial["missing"])
    assert partial["goods_comparison"] is None
    assert len(partial["missing"]) == 3
    context.update(rates={"USD": {"value": "100", "date": "2026-12-04"}})
    full = estimate(
        Decimal(100),
        "шт.",
        {
            **offer,
            "price_with_vat": None,
            "price_without_vat": Decimal(1000),
            "currency": "USD",
            "vat_rate": Decimal(20),
        },
        context,
        [],
    )
    assert full["goods_comparison"] == 120000
    assert not full["missing"]


def rule(**changes):
    return {
        "id": uuid4(),
        "enabled": True,
        "agreement_enabled": True,
        "whole_supplier": True,
        "stacking_mode": "exclusive",
        "discount_type": "percentage",
        "discount_value": Decimal(15),
        "priority": 1,
        "scopes": [],
        **changes,
    }


def test_discounts_only_apply_to_verified_terms(context, offer):
    applicable = rule(project_code="P-1")
    expired = rule(valid_until=date(2026, 11, 30))
    foreign = rule(organization_guid=uuid4())
    thresholds = rule(
        discount_value=Decimal(95), min_amount=Decimal(1001), amount_basis="goods_total"
    )
    selection = [expired, foreign, thresholds, applicable]
    assert estimate(Decimal(100), "шт.", offer, context, selection)["goods_total"] == 850
    for included in (True, None):
        assert (
            estimate(
                Decimal(100), "шт.", {**offer, "discount_included": included}, context, selection
            )["goods_total"]
            == 1000
        )


def test_exclusive_conflict_and_fixed_price(context, offer):
    fixed = rule(discount_type="fixed_price", discount_value=Decimal(890), currency="RUB")
    line = estimate(Decimal(100), "шт.", offer, context, [fixed])
    assert line["goods_total"] == 890
    conflict = estimate(Decimal(100), "шт.", offer, context, [fixed, rule()])
    assert conflict["missing"] == ["Порядок применения скидок неоднозначен"]


def test_supplier_distribution_only_uses_own_agreements(context, offer):
    s1, s2 = uuid4(), uuid4()
    assert s1 != s2
    rows = []
    for supplier in (s1, s2):
        rows.append(
            {
                **offer,
                "supplier_id": supplier,
                "supplier_name": str(supplier),
                "item_id": uuid4(),
                "allocation_id": uuid4(),
                "allocated_quantity": Decimal(100),
                "external_line_id": "1",
                "offer_version_id": uuid4(),
                "onec_guid": uuid4(),
                "onec_characteristic_guid": None,
                "supplier_onec_guid": uuid4(),
                "match_status": "exact",
                "excess_confirmed": False,
                "unit_code": "шт.",
                "source_type": "price_list",
                "original_name": "Насос",
                "delivery_terms": "Доставка",
            }
        )
    context["delivery"] = {str(s1): "25", str(s2): "30"}
    result = calculate(rows, {s1: [rule()]}, context)
    assert [Decimal(p["comparison_total"]) for p in result["plans"]] == [875, 1030]
