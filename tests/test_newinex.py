# tests/test_newinex.py
"""Схемы NEWINEX, связанные режимы и независимая OEM-цена."""

from decimal import Decimal

from app.infrastructure.sources.drive_facts import modes
from app.infrastructure.sources.newinex import NewinexParser
from tests.supplier_books import facts, original


def test_single_input_current_is_not_invented_for_second_mode():
    params = {}
    data = modes(
        params, {"Номинальный входной ток": ("38,5", "А"), "Мощность двигателя": ("18,5/22", "кВт")}
    )
    assert params["Номинальный входной ток"] == ("38.5", "А")
    assert [r["Мощность двигателя"]["value"] for r in data] == ["18.5", "22"]
    assert all(len(r) == 1 for r in data)


def test_all_newinex_sheets(settings):
    doc = original(NewinexParser, settings, "price_Ньюинекс_2026.xlsx")
    rows = {r["values"]["article"]: r for r in doc.rows}
    assert doc.price_date is None and len(rows) == len(doc.rows) == 225
    assert [s["lines"] for s in doc.counts["sheet_counts"].values()] == [
        15,
        10,
        16,
        17,
        32,
        32,
        26,
        15,
        5,
        20,
        23,
        7,
        7,
    ]
    assert all(
        r["values"]["currency"] is None and r["values"]["vat_mode"] == "unknown" for r in doc.rows
    )
    assert all(r["raw"]["source_terms"]["oem_discount_percent"] == "25" for r in doc.rows)
    for code, price, oem in [
        ("SRM-B-15-M", 29891, "22418.25"),
        ("SRM-B-5,5-A", 21121, "15840.75"),
        ("SRM-B-0,75", 12343, "9257.25"),
        ("SRM-B-0,75-K", 9384, "7038.00"),
    ]:
        r = rows[code]
        assert (
            Decimal(r["values"]["listed_price"]) == price
            and r["raw"]["source_terms"]["oem_price"] == oem
        )
        assert facts(r)["Встроенный байпас"] == "да"
    for code, power in [("SRM-B-115-M", "110"), ("SRM-B-18,5", "18")]:
        assert facts(rows[code])["Мощность двигателя"] == power and rows[code]["raw"]["issue"]
    assert {
        (facts(r)["Количество фаз"], facts(r)["Входное напряжение"])
        for r in doc.rows
        if r["sheet"].endswith("-KM")
    } == {("1", "220"), ("3", "380")}
    for r in [rows[a] for a in ("DST-1.5-KS-IP65", "DST-2.2-KS-IP65", "DST-4-KS-IP65")]:
        assert facts(r)["Степень защиты"] == "IP65" and r["raw"]["anchors"]["H"] == "H6"
    assert [[v["value"] for v in m.values()] for m in rows["DST-1,5-K"]["raw"]["modes"]] == [
        ["5", "3.8", "1.5"],
        ["5.8", "5.1", "2.2"],
    ]
    for code, value in [("ACL-0020-0M70-0,4SL", "0.7"), ("OCL-0020-0M35-0,4SL", "0.35")]:
        r = rows[code]
        assert facts(r)["Индуктивность"] == value and "Мощность двигателя" not in facts(r)
        assert r["raw"]["unverified_power"]["value"] == 7.5
    assert "Сопротивление" not in facts(rows["RXLG-60"])
    assert facts(rows["RXLG-200-320R-H- 200 Вт 320 Ом"])["Сопротивление"] == "320"
    assert facts(rows["CP-SRM-B-XX-K"])["Тип изделия"] == "Панель управления"
