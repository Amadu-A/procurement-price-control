# tests/test_ridan_cold.py
"""Синтетические проверки геометрии, независимости таблиц и базисов цен Ридан."""

from pathlib import Path

import pymupdf
import pytest
from openpyxl import Workbook

from app.infrastructure.sources.ridan.cold import parse
from app.infrastructure.sources.ridan.cold_base import money
from app.infrastructure.sources.ridan.cold_pdf import _cover_date


def test_controls_keep_code_and_applicability(tmp_path: Path):
    path = tmp_path / "example_15092025.xlsx"
    book = Workbook()
    w = book.active
    w.title = "Р-КИ99"
    w.append([None, None, None, "1 у.е. = 1 Евро ЦБ + 5% на день оплаты"])
    w.append(["Код", "Тип", "Описание", "Прайс лист"])
    w.append([None, None, None, "без НДС", "с НДС"])
    w.append(["001A01RI1", "Р-КИ 99", "Контроллер, 3 реле (промпак по 50 шт.)", 10, 12])
    w.append(["001A01R1", "Р-КИ 99", "Контроллер, 3 реле", 11, 13.2])
    w.append(["Дополнительные аксессуары"])
    w.append(["002G00R", "ДТ 2", "Датчик температуры NTC (10 кОм, 2 м)", 2, 2.4])
    book.save(path)
    result = parse("controls", path)
    a, b, c = result["rows"]
    assert a["pack"] == "50" and a["gross"] == "12"
    assert c["name"] == "Датчик температуры ДТ 2 NTC (10 кОм, 2 м), 002G00R"
    assert result["date"] == "2025-09-15"
    assert {x["from_code"] for x in result["links"]} == {a["code"], b["code"]}
    assert all(x["to_code"] == c["code"] for x in result["links"])


def test_restored_cross_refs_with_cyrillic(tmp_path: Path):
    path = tmp_path / "cross.xlsx"
    book = Workbook()
    s = book.active
    s.append(
        [
            "Наименование Danfoss",
            "Код Danfoss",
            "Код Ридан",
            "Наименование Ридан",
            "Примечание (отличие)",
        ]
    )
    s.append(["Клапан", "0001", "00С5R", "Другой клапан", "Присоединение"])
    s.append(["Клапан", "0002", " - ", None, "Обратитесь в поддержку"])
    book.copy_worksheet(s)
    book.save(path)
    result = parse("cross_pl40", path)
    assert not result["rows"]
    a, b = result["links"]
    assert (
        a["to_code"] == "00С5R" and len(a["occurrences"]) == 2 and a["comment"] == "Присоединение"
    )
    assert b["to_code"] is None and b["from_code"] == "0002"
    assert result["report"]["links"]["input"] == 4


def test_independent_prices_and_hidden_legacy(tmp_path: Path):
    path = tmp_path / "PL.xlsx"
    wb = Workbook()
    ref = wb.active
    ref.title = "ИСХОДНИК"
    ref["M1"] = "Цена без НДС"
    ref["N1"] = "Цена с НДС"
    ref.sheet_state = "hidden"
    w = wb.create_sheet("SFV-R")
    w["B2"] = "Клапаны"
    w.append(
        [
            "",
            "Кодовый номер",
            "Тип",
            "Цена без НДС",
            "Цена с НДС",
            "Группа скидок",
            "Цена без НДС",
            "Цена с НДС",
            "Склад",
            "",
            "",
            "",
            "",
            "Кодовый номер",
            "Описание",
            "Группа скидок",
            "Цена без НДС",
            "Цена с НДС",
            "Склад",
        ]
    )
    w.column_dimensions["D"].hidden = True
    w.column_dimensions["E"].hidden = True
    w.append(
        [
            "",
            "000R",
            "Клапан",
            77,
            99,
            "А",
            35,
            42.7,
            "●",
            "",
            "",
            "",
            "",
            "1+1R",
            "Комплект",
            "Б",
            10,
            12.2,
            "#N/A",
        ]
    )
    w.append(["", "003R", "Скрытый", None, None, "А", 44, 53.68, "◑"])
    w.row_dimensions[5].hidden = True
    wb.save(path)
    result = parse("industrial_cold", path)
    a, b, c = result["rows"]
    assert a["net"] == "35" and a["gross"] == "42.7"
    assert len(a["raw"]["excluded"]) == 2
    assert b["hidden"] and b["status"] == "blocked"
    assert c["code"] == "1+1R" and c["net"] == "10" and c["availability"] is None
    w["R3"] = "другая сумма"
    wb.save(path)
    with pytest.raises(ValueError, match="Изменилась шапка"):
        parse("industrial_cold", path)


@pytest.mark.parametrize("separator", ["х", "x", "×"])
def test_piece_and_pack_are_not_interchangeable(tmp_path: Path, separator: str):
    path = tmp_path / "mche.xlsx"
    wb = Workbook()
    w = wb.active
    w.title = "MCHE"
    w["A6"] = "Прайс от 28.08.2026"
    for idx, label in enumerate(
        [
            "Код",
            "Модель",
            "Применение",
            "Габариты",
            "Диаметр",
            "из наличия",
            "под заказ",
            "за 1 шт",
            "за упаковку",
            None,
            "Статус",
            "Складская",
        ],
        1,
    ):
        w.cell(8, idx, label)
    w.merge_cells("I8:J8")
    w["I9"] = "без НДС"
    w["J9"] = "с НДС 22%"
    w.append(
        [
            "0011R",
            "YX-I",
            "Конденсатор",
            separator.join(("800", "500", "25,4")),
            25,
            2,
            10,
            90,
            900,
            1098,
            "В наличии",
            "Нет",
        ]
    )
    wb.save(path)
    row = parse("mche", path)["rows"][0]
    assert (row["net"], row["gross"], row["unit"]) == ("90", None, "шт")
    assert (row["pack_net"], row["pack_gross"]) == ("900", "1098")
    assert row["pack"] is None  # Нет формулы в синтетической книге.
    assert row["min_stock"] == "2" and row["min_order"] == "10"
    assert [x["value"] for x in row["params"][:3]] == ["800", "500", "25,4"]


def test_alternate_prefix_and_no_free_price(tmp_path: Path):
    path = tmp_path / "bphe.xlsx"
    wb = Workbook()
    w = wb.active
    w.title = "RD-001"
    for prefix, value in [("111B", 30), ("001B", 45)]:
        w.append([None, f"Для кодов {prefix}"])
        w.append([None, "RD-001", value, 66, 8, 90, "H"])
    w.append([None, "Код", "Тип", None, "у.е. без НДС", "у.е. с НДС 22%"])
    w["G6"] = "Сторона 1"
    w["K6"] = "Сторона 2"
    w.append([None] * 6 + ["H1", "H2", "Q1", "Q2", "Q3", "Q6", "Q5", "Q4"])
    w.append([None, "001B03", "RD-001-30-4,5-H", None, 10, 12.2, "L3/4"])
    w.append([None, "111B01", "RD-001-30-3,0-H", None, None, 0])
    w.row_dimensions[9].hidden = True
    wb.save(path)
    a, b = parse("bphe", path)["rows"]
    assert any(p["value"] == "45" and p["unit"] == "бар" for p in a["params"])
    assert any("H1" in p["name"] and p["value"] == "L3/4" for p in a["params"])
    assert b["net"] is b["gross"] is None and b["status"] == "blocked"


def test_pdf_grid_price_and_merged_application(tmp_path: Path):
    path = tmp_path / "piston.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_font(fontname="test", fontbuffer=pymupdf.Font("cjk").buffer)
        for x in [20, 100, 250, 350, 420, 500]:
            page.draw_line((x, 100), (x, 160))
        for y in [100, 120, 160]:
            page.draw_line((20, y), (500, y))
        page.draw_line((20, 140), (250, 140))
        page.draw_line((350, 140), (500, 140))
        for y, vals in [
            (115, ["Код заказа", "Описание", "Применение", "без НДС", "с НДС 22%"]),
            (135, ["00001", "Клапан", "R100", "1998", "2437,56"]),
            (155, ["100-0037-00", "Фильтр", "", "12,5", "15,25"]),
        ]:
            for x, label in zip([21, 101, 251, 351, 421], vals, strict=True):
                if label:
                    page.insert_text((x, y), label, fontsize=7, fontname="test")
        doc.save(path)
    a, b = parse("piston_r", path)["rows"]
    assert a["code"] == "00001" and a["net"] == "1998"
    assert b["code"] == "100-0037-00" and b["net"] == "12.5"
    assert b["params"][0]["value"] == "R100"
    assert _cover_date("Прайс Лист 2026 действует с 01 ноября") == "2026-11-01"
    assert money("1 171,35") == "1171.35"
