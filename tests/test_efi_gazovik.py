# tests/test_efi_gazovik.py
"""Проверки формул, исходных координат, исполнения матриц и изоляции персональных цен."""

import os
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import Workbook

from app.application.source_ports import SourceFormatError
from app.domain.characteristics import dictionary
from app.domain.pricing import applies
from app.infrastructure.sources.efi import EfiParser
from app.infrastructure.sources.gazovik import GazovikParser
from app.infrastructure.sources.price_formats import tabular_price
from app.presentation.schemas import SourceConfig


def parse(path, profile, settings):
    config = SourceConfig(parser=profile).model_dump(exclude_none=True)
    parser = GazovikParser(settings) if profile == "gazovik_xlsx" else EfiParser(settings)
    with tabular_price(path, settings, config, lambda *_: None) as (xlsx, _):
        document = parser.parse_configured(xlsx, config, lambda *_: None)
    for row in document.rows:
        for field in row["raw"]["param"]:
            assert not dictionary().normalized(field["name"], field["value"], field["unit"] or "")[
                3
            ], field
    return document


def facts(item):
    return {p["name"]: p["value"] for p in item["raw"]["param"]}


def test_efi_discount_formula_is_bounded_and_personal_price_is_scoped(tmp_path, settings):
    book = Workbook()
    ws = book.active
    ws.title = "Запорная арматура"
    ws.append(
        ["Запорная арматура", None, None, None, None, None, "Введите вашу скидку", None, 0.12]
    )
    ws.append(
        [
            "Изображение",
            "Артикул",
            "Описание",
            "Ед. изм.",
            "Вес брутто",
            "Цена руб. без НДС",
            "Цена со скидкой",
        ]
    )
    ws.append(["Краны шаровые"])
    ws.append([None, "X01", "Кран DN15, PN1,6 МПа", "шт", 0.3, 100, "=ROUND(F4*(1-$I$1),2)"])
    path = tmp_path / "standard.xlsx"
    book.save(path)
    (row,) = parse(path, "efi_standard", settings).rows
    assert row["values"]["listed_price"] == "88.00" and facts(row)["Номинальное давление"] == "16"
    ws["G4"] = "=SUM(G1:G3)"
    book.save(path)
    with pytest.raises(SourceFormatError, match="формул"):
        parse(path, "efi_standard", settings)
    terms = {"source_terms": {"personal_recipient": "Компания", "requires_recipient_match": True}}
    assert not applies(terms, {}, date.today())
    assert not applies(terms, {"organization_guid": "org"}, date.today())
    assert applies(
        {**terms, "organization_guid": "org"}, {"organization_guid": "org"}, date.today()
    )


def test_gas_merge_preserves_rows_and_stable_keys_after_moving_table(tmp_path, settings):
    def render(offset):
        book = Workbook()
        sheet = book.active
        sheet.title = "MADAS_2"
        sheet.append(["Точную цену уточняйте, указаны в евро!"])
        for _ in range(offset):
            sheet.append([])
        sheet.append(["Дроссельные заслонки RGSF производства MADAS"])
        sheet.append(["DN", "Код", "Цена с НДС, €", "Код", "Цена с НДС, €"])
        sheet.append([50, "AB-50", "по запросу", "AB-50", 18])
        first = sheet.max_row
        sheet.append([65, "AB-65", None, "AB-65", "---"])
        sheet.merge_cells(start_row=first, end_row=first + 1, start_column=3, end_column=3)
        path = tmp_path / "madas.xlsx"
        book.save(path)
        return parse(path, "gazovik_xlsx", settings)

    parsed = render(0)
    assert parsed.counts["unique_items"] == 3
    assert len({(i["sheet"], i["row"]) for i in parsed.rows}) == 3
    assert {r["source_key"] for r in parsed.rows} == {r["source_key"] for r in render(3).rows}
    assert len({r["raw"]["price_cell"] for r in parsed.rows}) == 2


@pytest.fixture
def originals():
    return Path(os.environ.get("PPC_TEST_EFI_GAZ_DIR", "examples"))


def test_efi_four_originals(settings, originals):
    parsed = {}
    for kind, glob in (
        ("balancing", "Балансировка.xlsx"),
        ("standard", "Стандартная*.xlsx"),
        ("special", "Специальная*.xlsx"),
        ("personal", "Цена ВЗЛЕТ*.xls"),
    ):
        file = next(originals.glob(glob), None)
        if file is None:
            pytest.skip("Четыре оригинала ЭФИ не предоставлены")
        data = parse(file, "efi_" + kind, settings)
        assert data.price_date is None
        parsed[kind] = {r["source_key"]: r for r in data.rows}
    assert [len(parsed[k]) for k in ("balancing", "special", "standard", "personal")] == [
        45,
        464,
        217,
        10,
    ]
    all_rows = [row for sheet in parsed.values() for row in sheet.values()]
    assert sum(r["values"]["listed_price"] is not None for r in all_rows) == 705
    assert sum(r["values"]["currency"] == "USD" for r in all_rows) == 10
    future = {
        r["raw"]["future_article"]["code"]
        for r in parsed["balancing"].values()
        if "future_article" in r["raw"]
    }
    assert len(future) == 44 and len(future & parsed["standard"].keys()) == 19
    assert (
        "ZW20003" in future and parsed["balancing"]["BY-52851615"]["values"]["mpn"] == "BY-52851615"
    )
    assert set(parsed["personal"]) <= parsed["special"].keys()
    for code, row in parsed["personal"].items():
        assert row["values"]["brand"] == parsed["special"][code]["values"]["brand"] == "Duyar"
        assert (
            facts(row)["Пропускная способность Kvs"]
            != facts(parsed["special"][code])["Пропускная способность Kvs"]
        )
    for kind, code, amount in (
        ("balancing", "BY-52851615", "4834.85"),
        ("balancing", "BY-52851650", "11999.93"),
        ("special", "ZW20078", "599.20"),
        ("special", "T-3020-40", "290.02"),
        ("special", "BY-52181050", "40516"),
        ("special", "1.211.100.0015.9.1.4001", "86100"),
        ("special", "3.300.100.0015.9.1.0", "72400"),
        ("special", "СРК2388", "70766"),
        ("special", "ЭП-100-01", "38000"),
        ("standard", "ZW10040", "331.52"),
        ("standard", "ZW20003", "221.55"),
        ("personal", "T-3020-50", "15863.23"),
        ("personal", "T-3020-250", "219158.01"),
    ):
        assert Decimal(parsed[kind][code]["values"]["listed_price"]) == Decimal(amount)
    for kind, code in (("balancing", "T650"), ("special", "ZW90098")):
        assert "on_request" in parsed[kind][code]["values"]["price_flags"].values()
    assert all(row["sheet"] != "Price" and row["raw"]["param"] for row in all_rows)
    assert sum(row["sheet"] == "Электроприводы" for row in all_rows) == 8


def test_gazovik_original_matrix_coverage(settings, originals):
    path = originals / "price_gazovik_2026.xlsx"
    if not path.exists():
        pytest.skip("Оригинал Газовика не предоставлен")
    parsed = parse(path, "gazovik_xlsx", settings)
    reports = parsed.counts["sheet_coverage"]
    assert len(reports) == 27
    for field, count in (
        ("numeric", 3028),
        ("pair", 4),
        ("on_request", 193),
        ("free", 2),
        ("dash", 697),
        ("merged_ranges", 2269),
    ):
        assert sum(r.get(field, 0) for r in reports.values()) == count
    assert sum(reports[k]["numeric"] for k in reports if k.startswith("MADAS_")) == 300
    assert len({(r["sheet"], r["row"]) for r in parsed.rows}) == len(parsed.rows)
    rows = parsed.rows

    def matches(sheet, cell):
        return [r for r in rows if r["raw"]["sheet"] == sheet and r["raw"]["price_cell"] == cell]

    for sheet, cell, amount in (
        ("РЕГУЛЯТОРЫ", "E15", 7269),
        ("MADAS_1", "H49", 57),
        ("MADAS_2", "E39", 50),
        ("MADAS_3", "H14", 1170),
        ("MADAS_4", "H14", 240),
        ("СЧЕТЧИКИ_1", "E13", 174582),
        ("СЧЕТЧИКИ_2", "D15", 45140),
        ("СЧЕТЧИКИ_2", "D16", 47580),
        ("КРАНЫ_1", "D15", 2695),
        ("Компенсаторы", "C13", 14950),
        ("ALSO", "B15", 1657),
        ("Сигнализаторы_1", "B14", 5083),
        ("Термобрест_1", "B17", 10468),
        ("Термобрест_3", "B17", 28260),
        ("Термобрест_7", "G59", 20711),
    ):
        assert Decimal(matches(sheet, cell)[0]["values"]["listed_price"]) == amount
    rb = [r for r in rows if r["raw"]["source_model"] == "RB08Z X60"]
    assert {
        int(Decimal(facts(r)["Условный проход"])): int(Decimal(r["values"]["listed_price"]))
        for r in rb
    } == {65: 3094, 80: 3179}
    assert len({r["source_key"] for r in rb}) == 2
    assert len(matches("MADAS_2", "C47")) == 7
    assert [r["values"]["listed_price"] for r in matches("СЧЕТЧИКИ_1", "K19")] == [
        "306220.00",
        "278404.00",
    ]
    assert facts(matches("ALSO", "B15")[0])["Диаметр прохода"] == "15/10"
    assert "Условный проход" not in facts(matches("КЛАПАНЫ", "E15")[0])
    assert matches("КРАНЫ_1", "H74")[0]["values"]["listed_price"] is None
    assert sum(r["values"]["listed_price"] == "0.00" for r in rows) == 2
    assert all(r["raw"]["accessory"] for r in rows if r["values"]["listed_price"] == "0.00")
