# tests/test_adl_pricing.py
"""Цены АДЛ в карточке, подборе, повторном расчёте и ответе для 1С."""

from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.domain.adl_pricing import evaluate
from app.domain.specification_offers import candidate
from app.domain.specification_prices import choose_price, price_offer
from app.domain.specification_quantities import PriceUnavailable
from app.domain.specification_variants import _tariff

_DAY = date(2026, 12, 21)
_RATE = {
    "eur": "100",
    "effective": "2026-12-19",
    "day": _DAY.isoformat(),
    "url": "https://www.cbr.ru/scripts/XML_daily.asp",
}
_BASE = {
    "stamp": "2026-12-03T19:30:01",
    "series": "book",
    "line_id": "sheet!A1",
    "status": "priced",
    "net": "165",
    "currency": "ADL_UE",
    "formula": "1 у.е. = курс Евро ЦБ + 5%",
    "unit": "шт",
    "price_cell": "V18",
    "sheet": "Оборудование",
    "url": "https://adl.ru/files/book.xlsx",
}
_SPECIAL = {
    "series": "fall",
    "stamp": "2026-11-03",
    "line_id": "m",
    "code": "01234",
    "status": "candidate",
    "net": "6814.96",
    "quantity": "5",
    "unit": "шт",
    "currency": "RUB",
    "page": 19,
    "url": "https://adl.ru/files/sale.pdf",
}
_TERMS = {"adl": True, "base": _BASE, "promos": [_SPECIAL], "rate": _RATE}
_CONTEXT = {"comparison_currency": "RUB", "date": _DAY, "tax_comparison_mode": "without_vat"}
_OFFER = {
    "supplier_id": "a",
    "supplier_name": "АДЛ",
    "offer_id": "o",
    "offer_version_id": "v",
    "source_terms": _TERMS,
    "price_unit": "шт",
    "price_quantity": Decimal(1),
    "retail_price": Decimal("1"),
    "price_status": "numeric",
    "currency": "RUB",
}
_ROW = {"quantity": "5", "unit": "шт"}


def test_rub_and_conditional_unit_are_exclusive_and_reproducible():
    terms = {**_TERMS, "promos": []}
    price = evaluate(terms, day=_DAY)
    assert price["amount"] == Decimal("17325.00")
    assert "19.12.2026" in price["reason"] and "V18" in price["reason"]
    next_day = _DAY + timedelta(days=1)
    updated = {**terms, "rate": dict(_RATE, eur="101.12345", day=next_day.isoformat())}
    new = evaluate(updated, day=next_day)
    assert new["stamp"] == price["stamp"] == _BASE["stamp"]
    assert new["amount"] == Decimal("17519.64")
    assert evaluate(terms, day=_DAY) == price
    assert (
        evaluate({**terms, "rate": None, "base": dict(_BASE, currency="RUB")}, day=next_day)[
            "amount"
        ]
        == 165
    )


@pytest.mark.parametrize(
    "rate",
    [
        None,
        dict(_RATE, day="2026-12-20"),
        dict(_RATE, effective="2026-12-22"),
        dict(_RATE, eur="0"),
        dict(_RATE, url=""),
    ],
)
def test_no_stale_conversion_but_independent_promo_is_usable(rate):
    terms = {**_TERMS, "rate": rate}
    missing = evaluate(terms, Decimal(6), _DAY)
    assert (
        missing["amount"] is None
        and "курс" in missing["reason"]
        and "165 у. е." in missing["reason"]
    )
    assert evaluate(terms, Decimal(5), _DAY)["amount"] == Decimal("6814.96")


@pytest.mark.parametrize("formula", ["", "1 у.е. = курс Евро ЦБ + 15%", "не указано"])
def test_missing_or_unproven_formula(formula):
    price = evaluate({**_TERMS, "base": dict(_BASE, formula=formula)}, Decimal(6), _DAY)
    assert price["status"] == "invalid" and price["amount"] is None and "формул" in price["reason"]


def test_reissue_overlay_then_resume_last_regular_status():
    first = dict(_SPECIAL, series="previous", stamp="2026-10-14", net="100")
    terms = {**_TERMS, "promos": [first, _SPECIAL]}
    current = evaluate(terms, day=_DAY)
    assert current["chosen"] is _SPECIAL and current["stamp"] == "2026-11-03"
    for extra in ({"suspended": True}, {"valid_until": "2026-12-20"}):
        revised = dict(_SPECIAL, **extra)
        assert evaluate({**terms, "promos": [first, revised]}, day=_DAY)["chosen"] is first
        removed = evaluate({**terms, "promos": [revised]}, day=_DAY)
        assert removed["amount"] == Decimal("17325.00") and removed["stamp"] == _BASE["stamp"]
    for status, expected in (("request", "on_request"), ("empty", "missing")):
        base = dict(_BASE, net=None, status=status)
        assert evaluate({**terms, "base": base, "promos": []}, day=_DAY)["status"] == expected
    latest = dict(_SPECIAL, stamp="2026-12-08", suspended=True)
    assert (
        evaluate({**terms, "base": None, "promos": [_SPECIAL, latest]}, day=_DAY)["amount"] is None
    )


def test_conflicts_never_choose_the_cheapest_discount():
    same_day = dict(_SPECIAL, series="other", net="22")
    result = evaluate({**_TERMS, "promos": [same_day, _SPECIAL]}, day=_DAY)
    assert "Конфликт" in result["warning"] and result["chosen"] is _BASE
    cheaper = dict(_BASE, currency="RUB")
    lower = evaluate({**_TERMS, "base": cheaper}, day=_DAY)
    assert lower["amount"] == Decimal(165) and "ниже" in lower["warning"]
    same_price = dict(same_day, net=_SPECIAL["net"])
    assert evaluate({**_TERMS, "promos": [_SPECIAL, same_price]}, day=_DAY)["amount"] == Decimal(
        "6814.96"
    )


def test_stock_measure_and_partial_delivery():
    terms = dict(_TERMS, base=None)
    small = evaluate(terms, Decimal(5), _DAY)
    assert small["amount"] == Decimal("6814.96") and small["chosen"]["quantity"] == "5"
    too_large = evaluate(terms, Decimal(6), _DAY)
    assert too_large["amount"] is None and "частичная" in too_large["warning"]
    assert evaluate(terms, None, _DAY)["amount"] is None
    unknown = evaluate({**terms, "promos": [dict(_SPECIAL, quantity=None)]}, day=_DAY)
    assert "неизвестен" in unknown["warning"]
    for measure in (None, "м"):
        discrepancy = evaluate({**_TERMS, "promos": [dict(_SPECIAL, unit=measure)]}, day=_DAY)
        assert discrepancy["chosen"] is _BASE and "единица" in discrepancy["warning"]


def test_specification_quantity_source_url_agreements_and_onec():
    small = price_offer(
        _ROW, _OFFER, [{"discount_type": "percent", "discount_value": 50}], _CONTEXT
    )
    assert small["purchase_price"] == "6814.96" and small["total"] == "34074.80"
    assert small["price_date"] == "2026-11-03" and small["source_url"] == _SPECIAL["url"]
    assert small["vat_basis"] == "without_vat" and small["vat_rate"] is None
    assert small["discount_rule_ids"] == [] and small["is_estimated"]
    large = price_offer({**_ROW, "quantity": "6"}, _OFFER, [], _CONTEXT)
    assert large["purchase_price"] == "17325.00" and large["total"] == "103950.00"
    assert large["price_date"] == "2026-12-03" and large["source_url"] == _BASE["url"]
    assert _tariff(_OFFER, _CONTEXT, large)["purchase_price"] == "17325.00"
    onec = candidate(large, {"Units": "шт", "Quantity": "6"})
    assert onec["effective_unit_price"] == "17325.00"
    assert any("частичная" in msg and "19.12.2026" in msg for msg in onec["warnings"])
    assert (
        price_offer(_ROW, dict(_OFFER, minimum_order_quantity=Decimal(6)), [], _CONTEXT)[
            "purchase_price"
        ]
        == "17325.00"
    )


def test_invalid_or_expired_rate_never_leaks_cached_rub_price():
    expired = dict(_OFFER, source_terms={**_TERMS, "promos": [], "rate": None})
    assert choose_price(_ROW, [expired], {}, _CONTEXT) is None
    assert _tariff(expired, _CONTEXT) == {}
    with pytest.raises(PriceUnavailable, match="курс"):
        price_offer(_ROW, expired, [], _CONTEXT)
