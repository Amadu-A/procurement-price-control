# tests/test_adl_parser.py
"""Регрессии АДЛ на синтетических строках и контрольном наборе при его наличии."""

import hashlib
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import Workbook

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.adl.parser import parse
from app.infrastructure.sources.adl.pdf import Table, _block, _tables

SOURCE = Path("examples/ADL_Codex")


def test_visible_columns_nested_titles_and_currency(tmp_path, settings):
    path = tmp_path / "test.XLSX"
    book = Workbook()
    sheet = book.active
    sheet.column_dimensions["D"].hidden = True
    sheet.append(["Артикул", "Материал", "Тип", "у.е. без НДС", None, "Срок поставки"])
    sheet.append(["AA01A0123", "Сталь", "Серия 1", "12,45", None, "по запросу"])
    sheet.append(["AA01A0124", "Латунь", None, "99,00", None, "неделя"])
    sheet.merge_cells("D1:E1")
    sheet.merge_cells("D2:E2")
    sheet.merge_cells("C2:C3")
    sheet.append(["Артикул", "Наименование", "DN", None, "руб. без НДС"])
    sheet.append(["—", "Изделие", "50", None, 66])
    sheet.append([None, "1 у.е. = курс Евро ЦБ + 5%"])
    sheet["XFD6"].number_format = "0"
    book.save(path)
    book.close()
    first, second, third = parse(path, settings)
    assert (first["net"], first["currency"], first["price_cell"]) == (
        Decimal("12.45"),
        "ADL_UE",
        "D2",
    )
    assert first["name"] == "Серия 1" and first["formula_scope"] == "лист"
    assert first["delivery"] == "по запросу" and first["status"] == "priced"
    assert second["name"] == first["name"] and second["inherited"] == {"C": 2}
    assert second["net"] is None and second["status"] == "empty"
    assert not third["sku"] and not third["formula"]
    assert third["currency"] == "RUB" and "DN50" in third["display"]


def test_block_title_preserves_words_and_stops_at_table_boundaries(tmp_path, settings):
    path = tmp_path / "blocks.xlsx"
    book = Workbook()
    sheet = book.active
    columns = ["Артикул", "Тип", "Материал", "руб. без НДС"]
    sheet.append(columns)
    sheet.append(["  Шаровой кран   BV17 (р/р) или BV17 (с/c),\nDN 8-100  "])
    sheet.merge_cells("A2:D2")
    sheet.append(["AA01A0123", "Шаровой кран BV17.04.", "Нерж. сталь", 125])
    sheet.append(["Примечание. Цены указаны без НДС"])
    sheet.append(["AA01A0124", "Кран BV17", "Латунь", "по запросу"])
    sheet.append(["Указатель уровня"])
    sheet.append(["AA01A0125", "666-01", "Сталь", 145])
    sheet.append(columns)
    sheet.append(["AA01A0126", "Клапан", "Сталь", 155])
    sheet = book.create_sheet()
    sheet.append(columns)
    sheet.append(["AA01A0127", "Фильтр", "Сталь", 165])
    book.save(path)
    book.close()
    records = list(parse(path, settings))
    assert records == list(parse(path, settings))
    title = "Шаровой кран BV17 (р/р) или BV17 (с/c), DN 8-100"
    assert [r["display"] for r in records] == [
        title + " Шаровой кран BV17.04., Нерж. сталь",
        title + " Кран BV17, Латунь",
        "Указатель уровня 666-01, Сталь",
        "Клапан, Сталь",
        "Фильтр, Сталь",
    ]
    assert records[0]["name"] == "Шаровой кран BV17.04."
    assert records[0]["attributes"] == {"Материал": "Нерж. сталь"}
    assert records[1]["status"] == "request"


def test_title_before_columns_continuation_and_price_note(tmp_path, settings, xlsx):
    path = tmp_path / "title.xlsx"
    path.write_bytes(
        xlsx(
            [
                ["Раздел каталога"],
                ["Затворы DN 20–100"],
                ["мм, корпус — чугун"],
                ["GG-25, диск — сталь"],
                ["Артикул", "Модель", "руб. без НДС"],
                ["AA01A001", "КВ1", 10],
                ["Артикул", "Модель", "у.е. без НДС"],
                ["AA01A002", "КВ2", 1],
                ["Цены на затворы указаны без комплектующих"],
                ["Артикул", "Наименование товара", "руб. без НДС"],
                ["AA01A003", "Опция", 1],
                ["1 у.е. = курс Евро ЦБ + 5%"],
            ]
        )
    )
    title = "Затворы DN 20–100 мм, корпус — чугун GG-25, диск — сталь"
    assert [r["display"] for r in parse(path, settings)] == [
        title + " КВ1",
        title + " КВ2",
        "Опция",
    ]


def test_wrong_or_missing_conversion_rule(tmp_path, settings, xlsx):
    path = tmp_path / "test.xlsx"
    path.write_bytes(
        xlsx(
            [
                ["Артикул", "Модель", "у.е. без НДС"],
                ["ABC", "Клапан", 165],
                ["1 у.е. = курс Евро ЦБ + 6%"],
            ]
        )
    )
    (row,) = parse(path, settings)
    assert row["net"] == 165 and not row["formula"]
    with pytest.raises(SourceFormatError):
        list(parse(path, settings, format="pdf"))


@pytest.mark.parametrize(
    "broken",
    [
        ["Артикул", "Тип", "у.е. с НДС"],
        ["Артикул", "Тип", "руб. без НДС", "у.е. без НДС"],
        ["Артикул", "Вес", "руб. без НДС"],
        ["AB01B003"],
        [None, None, "192,00"],
    ],
)
def test_bad_header_or_unbound_row_rejects_price_list(tmp_path, settings, xlsx, broken):
    path = tmp_path / "broken.xlsx"
    path.write_bytes(
        xlsx([["Артикул", "Наименование", "руб. без НДС"], ["AB01A015", "Изделие", 10], broken])
    )
    with pytest.raises(SourceFormatError):
        list(parse(path, settings))


def test_pdf_audit_validates_code_and_both_amounts():
    table = Table(40, 150, "normal", 132, 485, 545)
    lines = [(132, 75, "001 234"), (210, 75, "Изделие"), (485, 75, "12,15"), (545, 75, "15,20")]
    (row,) = _block(table, lines, lines)
    assert row["code"] == "001234" and row["net"] == Decimal("12.15")
    with pytest.raises(ValueError):
        list(_block(table, lines, lines + [(132, 95, "789")]))
    with pytest.raises(ValueError):
        list(_block(table, lines[:-1], lines))
    with pytest.raises(ValueError):
        list(
            _tables(
                [
                    (135, 50, "Код"),
                    (475, 50, "Цена"),
                    (555, 50, "Цена"),
                    (475, 60, "руб. с НДС"),
                    (555, 60, "руб. без НДС"),
                ],
                800,
            )
        )


def test_pdf_lot_mismatch_rejected():
    table = Table(40, 150, "lot", 130, 502, 556)
    lines = [
        (130, 92, "123"),
        (175, 92, "AA01A123"),
        (280, 92, "Изделие"),
        (416, 92, "10"),
        (458, 92, "3"),
        (502, 92, "29"),
        (556, 92, "36"),
    ]
    with pytest.raises(ValueError, match="сумма партии"):
        list(_block(table, lines, lines))


@pytest.mark.skipif(not (SOURCE / "manifest.json").is_file(), reason="Локальные оригиналы АДЛ")
def test_local_manifest_and_source_cells(settings):
    manifest = json.loads((SOURCE / "manifest.json").read_text(encoding="utf-8"))
    excel = []
    pdf = []
    for item in manifest.values():
        path = SOURCE / "adl" / item["filename"]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == item["sha256"]
        rows = list(parse(path, settings))
        assert Counter(x["status"] for x in rows) == item["counts"]
        (pdf if path.suffix.lower() == ".pdf" else excel).extend(rows)
    assert len(excel) == 5869 and len({(x["file"], x["sheet"]) for x in excel}) == 77
    assert Counter(x["currency"] for x in excel if x["status"] == "priced") == {
        "RUB": 814,
        "ADL_UE": 4152,
    }
    assert all(x["formula"] for x in excel if x["currency"] == "ADL_UE" and x["net"])
    assert {x["row"] for x in excel if x["skip"]} == {109, 192, 193}
    products = {x["sku"]: x for x in excel}
    assert products["EC01B594280"]["net"] == 12080
    assert products["EN01A540617"]["net"] == Decimal("17.58")
    assert products["FT01D220964"]["net"] == Decimal("6.7")
    assert products["FT01D220964"]["inherited"]["B"] == 4
    assert "73 мм" in products["FT01D220964"]["display"]
    assert products["EA04A420539"]["status"] == "empty"
    assert all("КПП 095" in x["name"] for x in excel if x["sku"] == "GS02A462766")
    assert {x["attributes"]["DN"] for x in excel if x["sku"] == "BL09A661565"} == {"10", "15"}
    assert {x["attributes"]["PN"] for x in excel if x["sku"] == "BN01A79351"} == {"16", "25"}
    bv = products["BL01B404993"]
    assert bv["display"] == (
        "Шаровой кран полнопроходной BV17 (р/р) или BV17 (с/c), DN 8-100 "
        "Шаровой кран BV17.04.065.40., Нерж. сталь"
    )
    assert bv["attributes"]["DN"] == "65 р/р"
    assert products["DP02C111602"]["display"].startswith("Указатель уровня 666/166 ER, DN 20 ")
    assert all(
        x["display"].startswith("Горизонтальные насосы ГРАНПАМП ")
        for x in excel
        if x["name"] == "MHC 100-80-160"
    )
    assert {x["item_display"]: x["net"] for x in excel if x["name"] == "MHC 100-80-160"} == {
        "MHC 100-80-160, 11 кВт": Decimal("1211.46"),
        "MHC 100-80-160, 15 кВт": Decimal("1370.57"),
        "MHC 100-80-160, 18.5 кВт": Decimal("1863.38"),
    }
    assert len(pdf) == 590 and len({x["code"] for x in pdf if x["code"]}) == 475
    main = {x["code"]: x for x in pdf if x["file"] == "Price_ADL.pdf"}
    assert all(
        x["net"] == main[x["code"]]["net"] for x in pdf if x["file"] == "Price_ADL_Pumps.pdf"
    )
    assert {x["net"] for x in pdf if x["unit"] == "м"} == {Decimal("549.53"), Decimal("642.83")}
    assert main["79351"]["net"] == Decimal("961.15")
    lot = main["632399"]
    assert lot["net"] == Decimal("6814.96") and lot["quantity"] == 5
    assert lot["gross_source"] == Decimal("40889.76") and lot["lot_net"] == Decimal("34074.8")
    assert {
        x["pdf_section"] for x in pdf if x["file"] == "Price_ADL.pdf" and x["page"] in (15, 16, 17)
    } == {"Насосное оборудование"}
    assert {x["pdf_section"] for x in pdf if x["file"] == "Price_ADL.pdf" and x["page"] == 19} == {
        "Электрооборудование"
    }
    pump = main["396966"]
    assert pump["flow"] == "3,5" and pump["head"] == "6" and pump["quantity"] == 1
    assert pump["net"] == Decimal("5408.01")
