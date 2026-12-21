# tests/test_grandfar.py
"""Регрессии на независимые таблицы, исполнения, технические режимы и исходные цены."""

import os
from collections import Counter
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from app.application.source_ports import SourceFormatError
from app.composition.container import Container
from app.domain.catalog_characteristics import raw_parameters
from app.domain.characteristics import dictionary
from app.domain.product_identity import Evidence, group_products
from app.domain.specification_prices import price_offer
from app.domain.specification_quantities import PriceUnavailable
from app.domain.specification_variants import _tariff
from app.infrastructure.database.catalog import price_options
from app.infrastructure.database.imports import price_record
from app.presentation.schemas import SourceConfig

PROFILE = {"parser": "grandfar_xlsx"}
HEADERS = [
    "Модель",
    "DN",
    "Напряжение питания",
    "Мощность",
    "Ток",
    "Максимальная производ-ть",
    "Максимальный напор",
    "Максимальный размер частиц",
    "Номинальная частота вращения",
    "Цена",
    None,
    "КОД",
    "Размер присеодинения",
    "Размер направляющих",
    "Цена",
]
UNITS = [
    None,
    "дюйм",
    None,
    "кВт",
    "А",
    "м³/ч",
    "м",
    "мм",
    None,
    "USD с НДС",
    None,
    None,
    "мм",
    "дюйм",
    "USD с НДС",
]
PUMP = ["50WQ7-15-1.1", 2, "380В / 50Гц", 1.1, "3A", 29, 18.5, 25, "2900 об/мин (2)", 296]
CONTROL = {}


def parse(settings, path):
    return Container(settings).import_price.parse(
        path, dict(kind="xlsx", adapter="generic", config=PROFILE), lambda *_: None
    )


def params(row):
    return {p["name"]: (p["value"], p["unit"]) for p in row["raw"]["param"]}


def test_parallel_tables_shifted_and_conflict(settings, xlsx, tmp_path):
    path = tmp_path / "test_29.04.2026.xlsx"
    line = [*PUMP, None, "ACS-50", "DN50", '1"', 86]
    data = [
        [],
        ["WQ"],
        HEADERS,
        UNITS,
        line,
        PUMP,
        [*PUMP[:-1], 297],
        [None] * 11 + ["ACS-80", "DN80", '1.5"', "#N/A"],
    ]
    path.write_bytes(xlsx([[None] * 3 + r for r in data]))
    doc = parse(settings, path)
    assert doc.price_date is None and doc.counts["filename_date"] == "2026-04-29"
    rows = list(doc.rows)
    assert len(rows) == 5 and sum(r["primary"] for r in rows) == 3
    assert all(not r["values"]["is_available_in_source"] for r in rows[:3])
    assert [r["raw"]["source_price"] for r in rows[:3]] == [296, 296, 297]
    assert all(r["values"]["listed_price"] is None for r in rows[:3])
    assert rows[-2]["raw"]["price_cell"] == "R5" and rows[-2]["values"]["listed_price"] == "86.00"
    assert rows[-1]["values"]["price_flags"] == {"listed_price": "invalid"}
    assert "Мощность" not in params(rows[-2])
    for changed in ("RUB с НДС", "USD без НДС"):
        units = UNITS.copy()
        units[-1] = changed
        path.write_bytes(xlsx([HEADERS, units, line]))
        with pytest.raises(SourceFormatError, match="USD с НДС"):
            parse(settings, path)


def test_grandfar_identity_and_single_price(settings, xlsx, tmp_path):
    path = tmp_path / "pump.xlsx"
    path.write_bytes(xlsx([HEADERS, UNITS, PUMP]))
    row = list(parse(settings, path).rows)[0]
    values = row["values"]
    record = price_record(values, "price_list")
    record["source_terms"] = row["raw"]["source_terms"]
    assert [x["amount"] for x in price_options(record)] == [Decimal("296")]
    assert values["configuration"] == "1100 Вт" and "Количество фаз" not in params(row)
    assert row["raw"]["rpm_suffix"] == "(2)"

    def groups(other, incoming=values):
        return len(
            group_products(
                {1: Evidence.from_values(incoming, 1), 2: Evidence.from_values(other, 2)}
            ).members
        )

    name = "Насос GRANDFAR " + PUMP[0]
    assert groups(dict(name=name + " 380 В 1100 Вт")) == 1
    assert groups(dict(name=name + " 220 В")) == 2
    assert groups(dict(name=name + " 1.2 кВт")) == 2
    assert groups(dict(name=name + "*")) == 2
    assert groups(dict(name="Муфта GRANDFAR " + PUMP[0])) == 2
    assert groups(dict(name="Насос " + PUMP[0], brand="Другой", article=PUMP[0])) == 2
    assert groups(dict(values, variant="220 В")) == 2
    assert groups(dict(values, series="WQK")) == 2
    assert groups(dict(values, execution="чугун"), dict(values, execution="нержавеющая сталь")) == 2


def test_grandfar_real_workbook(settings):
    path = (
        Path(os.environ.get("PPC_TEST_GRANDFAR_DIR", "examples")) / "price_GRANDFAR_05.08.2026.xlsx"
    )
    if not path.is_file():
        pytest.skip("Необходим оригинал GRANDFAR")
    doc = parse(settings, path)
    rows = list(doc.rows)
    unique = {r["source_key"]: r for r in rows if r["primary"]}
    assert doc.price_date is None and doc.counts["filename_date"] == "2026-08-05"
    assert (doc.counts["sheets"], doc.counts["tables"], doc.counts["merges"]) == (10, 11, 82)
    assert len(rows) == 1639 and len(unique) == 1636
    assert Counter(r["raw"]["sheet"] for r in rows) == {
        "GEB-GEM": 108,
        "MEGA": 22,
        "GS-F (NEW)": 28,
        "UPS": 9,
        "GTD": 113,
        "CDL-CDLF": 632,
        "CHT-CHL-CHJ": 122,
        "GF-GFM": 162,
        "GSM": 207,
        "WQ+АТМ": 236,
    }
    assert [r["row"] for r in rows if not r["primary"]] == [214, 222, 226]
    assert sum("*" in k for k in unique) == 26
    assert sum(k.startswith("ACS-") for k in unique) == 12
    assert sum("modes" in r["raw"] for r in rows) == 37
    for r in rows:
        v = r["values"]
        assert v["currency"] == "USD" and v["vat_mode"] == "included" and not v.get("vat_rate")
        assert v.get("retail_price") is None and v.get("price_without_vat") is None
        assert not any(dictionary().fact(**p)[1] for p in r["raw"]["param"])
        assert {
            dictionary().fact(*triple)[0]["name"] for triple in raw_parameters(r["raw"])
        } == set(params(r))
        p = params(r)
        if v["series"] == "ACS":
            assert "Тип насоса" not in p and "Напряжение питания" not in p
        else:
            assert v["configuration"] and v["size"] and v["variant"]
            assert sum(k.startswith(("Максимальный напор", "Номинальный напор")) for k in p) == 1
            assert (
                sum(
                    k.startswith(("Максимальный расход", "Номинальная производительность"))
                    for k in p
                )
                == 1
            )
    invalid = [
        r["raw"]["price_cell"]
        for r in rows
        if r["values"]["price_flags"] == {"listed_price": "invalid"}
    ]
    assert invalid == [f"J{i}" for i in range(112, 119)] + ["K13"]
    for model, expected in CONTROL.items():
        amount = unique[model]["values"]["listed_price"]
        assert (Decimal(amount) == Decimal(expected)) if expected else amount is None
    for items, total, count in [(rows, "6265905.60", 1631), (unique.values(), "6255024.60", 1628)]:
        prices = [
            Decimal(r["values"]["listed_price"]) for r in items if r["values"]["listed_price"]
        ]
        assert (sum(prices), len(prices), min(prices), max(prices)) == (
            Decimal(total),
            count,
            86,
            39962,
        )

    def param(k):
        return params(unique[k])

    assert param("GEB25-4-180")["Присоединительная резьба"] == ("G1½", "дюйм")
    assert param("GEB25-4-180")["Min мощность"] == ("9", "Вт")
    assert param("GEB25-4-180")["Максимальная мощность"] == ("60", "Вт")
    assert param("GEM32-120FN")["Максимальная мощность"] == ("329", "Вт")
    assert param("MEGA40-40F 250")["Условный проход"] == ("40", "мм")
    assert param("MEGA50-120F 280")["Min мощность"] == ("20.2", "Вт")
    assert [m["Мощность"]["value"] for m in unique["GS32-6-220TF"]["raw"]["modes"]] == [
        "250",
        "175",
        "155",
    ]
    assert unique["GS32-6-220TF"]["raw"]["modes"][1]["Ток"]["value"] == "0.29"
    assert param("UPS25-16-230T")["Максимальный напор по режимам"] == ("16 / 13 / 11", "м")
    assert "Ток по режимам" not in param("UPS25-16-230T")
    assert param("GTD32-18-11/2")["Мощность"] == ("1.1", "кВт")
    assert param("GTD32-18-11/2")["Присоединительный размер"] == ("32×32", "мм")
    assert param("CDL1-2T")["Номинальный напор"] == ("11.5", "м")
    assert [param("CDLF200-40" + s)["Номинальный напор"][0] for s in ("-2AT", "-AT", "T")] == [
        "118",
        "128",
        "138",
    ]
    assert param("CHT2-20T")["Ток при соединении треугольником"] == ("1.7", "А")
    assert param("CHT2-20T")["Ток при соединении звездой"] == ("1", "А")
    assert param("CHT2-20")["Материал патрубков"] == ("чугун", None)
    assert param("GFm32-125B*")["Материал рабочего колеса"] == ("нержавеющая сталь", None)
    assert param("GSM32-160C*")["Максимальное рабочее давление"] == ("20", "бар")
    for model in ("GFm40-160C", "GF80-200E/4", "GSM65-160C/4", "GSM250-400B/4"):
        assert "Ток" not in param(model) and unique[model]["raw"]["columns"]["F"] == 0
    assert param(PUMP[0])["Ток"] == ("3", "А")
    assert "Максимальный размер частиц" not in param("WQK100-20-11L3")
    assert param("ACS-600")["Размер направляющих муфты"] == ("2.5", "дюйм")


def test_chi_nominal_columns_and_missing_current(settings, xlsx, tmp_path):
    assert SourceConfig.model_validate(PROFILE).structured_only
    path = tmp_path / "pumps.xlsx"
    headers = [*HEADERS[:5], "Номинальная производ-ть", "Номинальный\nнапор", "Цена"]
    units = [*UNITS[:7], "USD с НДС"]
    pump = ["CHI9-270T", "2×2", "380В / 50Гц", 4, "-", 9, 127, 123.45]
    path.write_bytes(xlsx([headers, units, pump]))
    (row,) = parse(settings, path).rows
    fields = params(row)
    assert row["source_key"] == "CHI9-270T" and row["values"]["series"] == "CHI"
    assert fields["Тип насоса"] == ("горизонтальный многоступенчатый центробежный", None)
    assert fields["Номинальная производительность"] == ("9", "м³/ч")
    assert fields["Номинальный напор"] == ("127", "м")
    assert "Ток" not in fields and row["raw"]["columns"]["E"] == "-"
    assert row["values"]["listed_price"] == "123.45"
    path.write_bytes(xlsx([[*HEADERS[:7], "Цена"], units, pump]))
    with pytest.raises(SourceFormatError, match="производительности и напора"):
        parse(settings, path)


def test_grandfar_usd_without_publication_date(settings, xlsx, tmp_path):
    path = tmp_path / "pumps.xlsx"
    path.write_bytes(xlsx([HEADERS, UNITS, PUMP]))
    (row,) = parse(settings, path).rows
    seen = datetime(2026, 12, 14, tzinfo=UTC)
    offer = price_record(row["values"], "price_list")
    offer.update(
        source_terms=row["raw"]["source_terms"],
        purchase_price_field=row["pricing"]["purchase_price_field"],
        supplier_name="Пример",
        offer_id=1,
        supplier_id=1,
        offer_version_id=1,
        price_date=None,
        catalog_seen=seen,
        undated_price=True,
    )
    need = dict(row_id=1, unit="шт", quantity="2")
    context = dict(
        date=date(2026, 12, 21), comparison_currency="USD", tax_comparison_mode="with_vat"
    )
    result = price_offer(need, offer, [], context)
    assert result["total"] == "592.00" and result["currency"] == "USD"
    assert result["price_date"] is None and result["last_checked_at"] == str(seen)
    assert _tariff(offer, context)["price_date"] is None
    with pytest.raises(PriceUnavailable, match="Валюта USD"):
        price_offer(need, offer, [], dict(context, comparison_currency="RUB"))


def test_grandfar_2026_workbook(settings):
    path = Path(os.environ.get("PPC_TEST_GRANDFAR_DIR", "examples")) / "price_GRANDFAR_2026.xlsx"
    if not path.is_file():
        pytest.skip("Необходим оригинал GRANDFAR с серией CHI")
    doc = parse(settings, path)
    rows = list(doc.rows)
    by_model = {r["source_key"]: r for r in rows}
    assert doc.price_date is None and "filename_date" not in doc.counts
    assert (doc.counts["sheets"], doc.counts["tables"]) == (9, 10)
    assert len(rows) == len(by_model) == 1904
    assert all(r["primary"] for r in rows)
    assert doc.counts["priced_rows"] == 1903 and doc.counts["invalid_prices"] == 1
    assert Counter(r["raw"]["sheet"] for r in rows) == {
        "GEB-GEM": 108,
        "GS-F (NEW)": 28,
        "UPS": 7,
        "GTD": 113,
        "CDL-CDLF": 790,
        "CHT-CHI-CHL-CHJ": 256,
        "GF-GFM": 162,
        "GSM": 207,
        "WQ+АТМ": 221 + 12,
    }
    series = Counter(r["values"]["series"] for r in rows)
    assert (series["CHI"], series["CDL"], series["CDLF"], series["ACS"]) == (134, 395, 395, 12)
    assert {"WQK100-20-11L3", "WQK80-40-18.5L3", "WQK80-45-22L3", "GFm32-125A*"} <= by_model.keys()
    assert not {"UPS32-8-200F", "UPS40-12-250TF"}.intersection(by_model)
    no_current = Counter()
    for model, row in by_model.items():
        values, raw = row["values"], row["raw"]
        assert raw["model"] == raw["article"] == model
        assert values["currency"] == "USD" and values["vat_mode"] == "included"
        assert values["unit"] == values["price_unit"] == "шт." and values["price_quantity"] == "1"
        assert not values.get("vat_rate")
        assert raw["source_terms"]["single_gross_price"] is True
        assert values.get("retail_price") is None and values.get("price_without_vat") is None
        assert not any(dictionary().fact(**field)[1] for field in raw["param"])
        if values["series"] in {"CDL", "CDLF"} and raw["columns"]["G"] == "-":
            no_current[values["series"]] += 1
            assert "Ток" not in params(row)
        if values["series"] in {"GS", "UPS"}:
            assert len(raw["modes"]) == 3
        if model == "GFm40-160C":
            assert raw["price_cell"] == "K13" and raw["source_price"] == 0
            assert values["listed_price"] is None
            assert row["observed_prices"]["listed_price"] == "invalid"
        else:
            assert Decimal(values["listed_price"]) > 0
    assert no_current == {"CDL": 79, "CDLF": 79}

    def check_price(model, cell, amount):
        row = by_model[model]
        assert row["raw"]["price_cell"] == cell
        assert Decimal(row["values"]["listed_price"]) == amount

    check_price("CHI1-20", "J5", 206)
    check_price("CHI1-30", "J6", 216)
    chi = params(by_model["CHI1-20"])
    assert chi["Номинальная производительность"] == ("1", "м³/ч")
    assert chi["Номинальный напор"] == ("18", "м")
    assert chi["Мощность"] == ("0.25", "кВт")
    assert chi["Напряжение питания"] == ("220", "В")
    assert params(by_model["CHI1-30"])["Номинальный напор"] == ("25", "м")
    check_price("CDL95-1-1T", "K269", 2679)
    cdl = params(by_model["CDL95-1-1T"])
    assert cdl["Номинальная производительность"] == ("95", "м³/ч")
    assert cdl["Номинальный напор"] == ("16", "м")
    assert cdl["Мощность"] == ("5.5", "кВт") and "Ток" not in cdl
    check_price("50WQ15-15-1.5", "K6", 395)
    check_price("ACS-65", "P6", 126)
    assert "Мощность" not in params(by_model["ACS-65"])
    gtd = [r for r in rows if r["raw"]["sheet"] == "GTD" and 112 <= r["row"] <= 118]
    assert [r["raw"]["price_cell"] for r in gtd] == [f"J{i}" for i in range(112, 119)]
    assert [Decimal(r["values"]["listed_price"]) for r in gtd] == [
        16525,
        18461,
        21318,
        28909,
        33233,
        37391,
        39499,
    ]
