# tests/test_rosma_book.py
"""Регрессии профиля РОСМА без коммерческого прайса и внешних зависимостей."""

import csv
from pathlib import Path

import pytest
from openpyxl import Workbook

from app.application.product_indexing import index_text
from app.application.source_ports import SourceFormatError
from app.domain.catalog import fingerprint
from app.infrastructure.sources.rosma import RosmaParser, detail, write_categories
from app.infrastructure.sources.rosma_groups import category
from app.infrastructure.sources.rosma_marking import device


def parse(settings, path: Path, code=123, mask="00000000000", *, duplicate=False, gap=False):
    """Моделирует горизонтальные объединения, скрытые строки и переход между ветвями."""
    book = Workbook()
    sheet = book.active
    sheet["A1"] = "Прайс на 6 февраля 2026 г."
    for column, title in zip(
        "ADGJL", ("Код", "Номенклатура", "Цена с НДС", "Скидка", "Цена со скидкой"), strict=True
    ):
        sheet[column + "2"] = title
    for row, level, title in (
        (3, 0, "СТАНДАРТ (для прайс листа)"),
        (4, 1, "Манометры ТМ серии 10"),
        (5, 2, "ТМ-110Р (до 10МПа)"),
        (7, 1, "БТ серии 211"),
        (8, 2, "Осевое присоединение"),
        (10, 1, "Дополнительное оборудование"),
        (11, 2, "Дополнительное оборудование"),
        (13, 1, "Группа без позиций"),
    ):
        sheet.row_dimensions[row].outlineLevel = level
        sheet.merge_cells(f"A{row}:F{row}")
        sheet[f"A{row}"] = title
    sheet.row_dimensions[5].hidden = True
    sheet.row_dimensions[6].hidden = True
    sheet["G5"] = 9999
    for row, value, number_format, marking, price in (
        (6, code, mask, "ТМ-110Р.00(0-0,1MPa)G1/8.2,5", 345),
        (9, 92, '"УТ-"00000000', "БТ-31.211(-40-+60°С)G1/2.64.2,5", 750),
        (
            12,
            "00000000123" if duplicate else "00000000007",
            "General",
            "Передний фланец для ТМ-110Р IP54",
            27,
        ),
    ):
        sheet.row_dimensions[row].outlineLevel = 4 if gap and row == 6 else 3
        sheet.merge_cells(f"A{row}:C{row}")
        sheet.merge_cells(f"D{row}:F{row}")
        sheet[f"A{row}"] = value
        sheet[f"A{row}"].number_format = number_format
        sheet[f"D{row}"] = marking
        sheet[f"G{row}"] = sheet[f"L{row}"] = price
    book.save(path)
    book.close()
    return RosmaParser(settings).parse_configured(path, {}, lambda *_: None)


def test_typed_names_codes_group_report_and_stable_keys(settings, tmp_path):
    """Различает ценовой заголовок, код артикула, исходную маркировку и совместимость."""
    path = tmp_path / "source.xlsx"
    doc = parse(settings, path)
    gauge, thermometer, accessory = doc.rows
    code = "00000000123"
    assert gauge["source_key"] == "rosma-" + fingerprint([code])
    assert gauge["values"]["article"] == gauge["values"]["mpn"] == gauge["values"]["sku"] == code
    assert gauge["raw"]["columns"]["A"] == 123 and gauge["raw"]["hidden"]
    assert gauge["raw"]["source_group_hidden"] == [5]
    assert (
        gauge["values"]["name"]
        == "Манометры ТМ серии 10 · ТМ-110Р.00(0-0,1MPa)G1/8.2,5 · РОСМА 00000000123"
    )
    assert gauge["values"]["price_with_vat"] == "345.00"
    assert gauge["raw"]["name"] == gauge["raw"]["columns"]["D"]
    assert "до 10МПа" not in gauge["values"]["name"]
    search = index_text(gauge["values"])
    assert all(
        fragment in search for fragment in ("Манометры ТМ серии 10", gauge["raw"]["marking"], code)
    )
    assert "до 10МПа" not in search
    assert any(
        f["name"] == "Верхний предел измерения давления" and f["value"] == "0.1"
        for f in gauge["raw"]["param"]
    )
    assert thermometer["values"]["article"] == "УТ-00000092"
    assert thermometer["values"]["model"] == "БТ-31.211"
    assert thermometer["values"]["series"] == "211"
    assert (
        thermometer["values"]["name"]
        == "Биметаллический термометр · Осевое присоединение · −40…+60 °C · Длина погружной части 64 мм · БТ-31.211(-40-+60°С)G1/2.64.2,5 · РОСМА УТ-00000092"
    )
    assert accessory["values"]["category_path"] == ["Дополнительное оборудование"]
    assert not accessory["values"]["model"]
    facts = {f["name"]: f["value"] for f in accessory["raw"]["param"]}
    assert facts["Тип изделия"] == "Передний фланец" and "ТМ-110Р" in facts["Совместимость"]
    assert "Степень защиты" not in facts
    report_path = tmp_path / "categories.csv"
    result = write_categories(doc, report_path)
    assert result["rows"] == 3 and result["headers"] == 8
    assert result["priced_headers"] == result["lost_groups"] == result["duplicate_headers"] == 1
    assert not result["boundary_errors"] and not result["names_without_type"]
    with report_path.open(encoding="utf-8-sig") as file:
        by_row = {row["row"]: row for row in csv.DictReader(file)}
    assert by_row["5"]["first"].startswith("6 |") and by_row["13"]["empty"] == "1"
    assert by_row["5"]["hidden"] == "True"
    same = parse(settings, path, code=code, mask="General")
    assert [r["source_key"] for r in same.rows] == [r["source_key"] for r in doc.rows]


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(code=123, mask="General"),
        dict(code="123", mask="00000000000"),
        dict(code="6000000000123"),
        dict(code=123.1),
        dict(duplicate=True),
        dict(gap=True),
    ],
)
def test_unproven_or_duplicate_code_or_wrong_level_rejected(settings, tmp_path, kwargs):
    """Укорачивание, восстановление нулей без маски и наследование пропущенной ветви запрещены."""
    with pytest.raises(SourceFormatError):
        parse(settings, tmp_path / "bad.xlsx", **kwargs)


@pytest.mark.parametrize(
    "group,marking",
    [
        ("ТМ-510Т (16-60МПа)", "ТМ-520ТЭ.00(0-60MPa)M20x1,5.1,0"),
        ("БТ-32.211-150", "БТ-32.211(0-100°С)G1/2.120.2,5"),
        ("БТ-31.211-100", "БТ-31.212(0-450°С)G1/2.100.2,5"),
        ("ТМ-510Р (до 10МПа)", "ТМ-510Р.03(0-16MPa)M20x1,5.1,5.IP54"),
    ],
)
def test_marking_wins(group, marking):
    """При расхождении остаётся ссылка на первичный заголовок, приоритет имеет маркировка."""
    path = ["СТАНДАРТ (для прайс листа)", group]
    facts, _ = detail(marking, path)
    visible, issue = category(path, facts)
    assert group in issue and group not in visible and facts["Модель"] in visible


def test_signs_and_npt():
    """У слитного диапазона + разделяет числа, NPT остаётся типом резьбы."""
    relay = device("РТ-1-(-15+15C)-1", [])
    assert relay["Нижний предел измерения температуры"] == ("-15", "°C")
    assert relay["Верхний предел измерения температуры"] == ("15", "°C")
    gauge = device("ТМД-1-521Р(0-10kPa)100kPa.2xNPT1/8.1,5", [])
    assert gauge["Резьба присоединения"] == "NPT1/8" and gauge["Тип резьбы"] == "NPT"
    assert gauge["Количество присоединений"] == "2"


def test_wrong_heading_type_is_discarded():
    """Мановакуумметр в заголовке не заменяет манометр из строки."""
    path = [
        "СТАНДАРТ (для прайс листа)",
        "ТМ серии 11 аммиачные",
        "Мановакууметры ТМВ серии 11 NH3",
        "ТМВ-611 NH3",
    ]
    facts = device("ТМ-611Р.00(0-0,4MPa)/(-30-+0°C)M20x1,5.1,5.NH3.Двойная шкала", path)
    labels, issue = category(path, facts)
    assert issue and labels == ["ТМ серии 11 аммиачные", "ТМ-611Р"]
