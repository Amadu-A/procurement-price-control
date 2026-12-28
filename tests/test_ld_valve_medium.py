# tests/test_ld_valve_medium.py
"""Исполнение LD Pride проверяется по своей строке даже после новой поставки."""

import pytest

from app.domain.catalog_evidence import explicit
from app.domain.ld_fittings import valve_medium
from app.domain.product_identity import Evidence, conflict, differences, group_products, known
from app.domain.source_conflicts import replacement

SHORT = "47.32.В-Н.Р"
WATER = "Кран шаровой латунный LD Pride 47.32.В-Н.Р с биркой LD 47.122.2.32.M02"
GAS = "Кран шаровой латунь газ Pride Ду 32 Ру25 аналог 11б27п1 LD 47.32.В-Н.Р"


def _row(name):
    return {"name": name, "brand": "LD", "article": SHORT}


@pytest.mark.parametrize(
    ("name", "value", "quote"),
    [
        (GAS, "да", "газ Pride"),
        (WATER, "нет", "LD 47.122.2.32.M02"),
        (WATER + " GAS", "да", "LD 47.122.2.32.M02 GAS"),
    ],
)
def test_own_valve(name, value, quote):
    row = _row(name)
    assert valve_medium(row) == (value, quote)
    facts = [f for f in explicit(row) if f["name"] == "Газовый"]
    assert [(f["value"], f["evidence"]) for f in facts] == [(value, quote)]
    assert Evidence.from_values(known(row)).values["ld_medium"] == value


@pytest.mark.parametrize(
    "name",
    [
        "Кран шаровой латунь Pride " + SHORT,
        "Рычаг для крана газ Pride LD " + SHORT,
        WATER + " CE",
        WATER + "-GAS",
        WATER + " и LD 47.112.2.32.M02 GAS",
        WATER.replace("с биркой", "вместо"),
        WATER.replace("латунный", "газ"),
        GAS.replace("газ", "не газ"),
        GAS.replace("газ", "аналог газ"),
        GAS.replace("газ", "для газ"),
    ],
)
def test_unproven_medium(name):
    assert valve_medium(_row(name)) is None
    assert "ld_medium" not in Evidence.from_values(_row(name)).values
    assert valve_medium(dict(_row(GAS), brand="другой")) is None


def test_medium_conflict_and_reused_source_code():
    a, b = [Evidence.from_values(_row(name)) for name in (GAS, WATER)]
    assert conflict(a, b) == conflict(b, a) == "ld_medium"
    assert replacement(a.values, b.values, differences(a, b))
    for row in (dict(_row(WATER), price=123), _row("Кран шаровой Pride " + SHORT)):
        same = Evidence.from_values(row)
        assert not replacement(b.values, same.values, differences(b, same))


def test_incomplete_third_offer_does_not_connect_gas_to_water():
    items = {
        i: Evidence.from_values(_row(name), i)
        for i, name in enumerate((GAS, WATER, "Кран шаровой Pride " + SHORT))
    }
    assert group_products(items).members == [(0,), (1,), (2,)]
    items[2] = Evidence.from_values(_row(WATER + " GAS"), 2)
    assert group_products(items).members == [(0, 2), (1,)]
