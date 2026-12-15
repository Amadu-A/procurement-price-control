# tests/test_elcom.py
"""Розница, конфликтующие обозначения и типы оборудования ЭЛКОМ."""

from app.infrastructure.sources.elcom import ElcomParser, accessory
from tests.supplier_books import facts, original


def test_console_is_not_drive():
    f = {}
    assert accessory("Пульт управления EN-LCD2 для ESQ-500/600", "Пульт управления", f) == "EN-LCD2"
    assert f["Совместимое оборудование"] == "ESQ-500/600"


def test_elcom_full_calculator(settings):
    doc = original(ElcomParser, settings, "price_01.08.2026_ЭЛКОМ.xlsx")
    rows = {r["values"]["article"]: r for r in doc.rows}
    assert len(rows) == len(doc.rows) == doc.counts["calculator_verified"] == 729
    assert str(doc.price_date) == "2026-08-01"
    assert [s["lines"] for s in doc.counts["sheet_counts"].values()] == [
        255,
        62,
        27,
        109,
        92,
        16,
        8,
        48,
        23,
        22,
        23,
        44,
    ]
    for r in doc.rows:
        t = r["raw"]["source_terms"]
        assert t["calculator_discount_percent"] == ("27" if r["sheet"] == "ПЧ ESQ" else "0")
        assert (
            r["values"]["price_with_vat"] == r["values"]["retail_price"]
            and r["values"]["vat_rate"] is None
        )
    for a, price in {
        "08.04.304917": "17971.82",
        "08.05.000959": "26721.60",
        "08.03.000124": "15759.60",
        "08.06.000994": "7145.54",
        "08.06.000948": "6689.26",
        "08.06.02.001050": "38774.04",
        "08.04.000572": "33029.06",
        "08.06.04.001051": "2269.20",
        "08.06.000999": "8974.32",
        "08.06.03.001123": "165251.44",
        "08.06.03.001082": "61032.94",
    }.items():
        assert rows[a]["values"]["retail_price"] == price
    assert facts(rows["08.04.304546"])["Модель"] == "ESQ-770-4T3550G/4000P"
    assert rows["08.04.000891"]["raw"]["modes"][1]["Номинальный ток"]["value"] == "340"
    assert facts(rows["08.05.000959"])["Встроенный шунтирующий контактор"] == "да"
    r = rows["08.03.000161"]
    assert r["values"]["brand"] == "Hyundai" and "stock_status" not in r["raw"]["source_terms"]
    assert "3800HFP" in r["raw"]["issue"] and "3750HFP" in r["raw"]["issue"]
    assert facts(rows["08.06.000999"])["Тип изделия"] == "Ферритовый фильтр"
    assert facts(rows["08.06.04.001051"])["Сопротивление"] == "10"
    r = rows["08.03.000524"]
    assert (
        facts(r)["Мощность резистора"] == "22500" and r["raw"]["issue"] and not r["values"]["mpn"]
    )
