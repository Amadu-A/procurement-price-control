# tests/test_xlsx_profiles.py
"""Проверки общей шапки, категорий и профиля источника."""

from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import Workbook
from openpyxl.styles import Alignment
from pydantic import ValidationError

from app.application.import_profile import import_hashes
from app.application.source_ports import SourceFormatError
from app.infrastructure.database.imports import price_record
from app.infrastructure.sources.generic import GenericParser
from app.infrastructure.sources.santech.rules import dates
from app.presentation.schemas import SourceConfig

PROFILE = Path("tests/fixtures/valtec_profile.json")


def profile() -> dict:
    return SourceConfig.model_validate_json(PROFILE.read_text(encoding="utf-8")).model_dump(
        mode="json",
        exclude_none=True,
    )


def parse(settings, tmp_path, book, config):
    path = tmp_path / "profile.xlsx"
    book.save(path)
    book.close()
    return GenericParser(settings).parse_configured(path, config, lambda *_: None)


def test_hierarchy_merged_headers_changed_order_and_price_priority(settings, tmp_path):
    cfg = profile()
    cfg["commercial"]["unit"] = "рул."
    book = Workbook()
    sheet = book.active
    sheet.title = "Лист_1"
    sheet.append(["Прайс-лист на 19 октября 2026\u00a0г."])
    sheet.append([])
    labels = [
        "Артикул",
        "Марка (бренд)",
        "Номенклатура",
        "Оптовая цена",
        "Код",
        "Упак.",
        "Розничная цена",
        "MOQ",
    ]
    sheet.append(labels)
    sheet.append([None, None, None, "Цена", None, None, "Цена", None])
    for letter in "ABCEFH":
        sheet.merge_cells(f"{letter}3:{letter}4")
    sheet.append([None, None, "Группа", None, "G00"])
    sheet.append([None, None, "Подгруппа", None, "G01"])
    sheet["C6"].alignment = Alignment(indent=2)
    sheet.append(["01-00", None, " Деталь   01 ", "По запросу", "001", "шт", 125, 2])
    sheet.append([None, None, "Другая группа", None, "G90"])
    sheet.append(["01-00", None, "Деталь 01", "По запросу", "001", "шт.", 125, 2])
    sheet.append(["02", "Марка", "Фильтр", "22,5", "002", "пог.м", 40, 3])
    cfg["commercial"]["minimum_order_quantity"] = "10"
    result = parse(settings, tmp_path, book, cfg)
    assert str(result.price_date) == "2026-10-19"
    assert result.counts["categories"] == 3
    assert result.counts["retail_prices"] == 3
    assert result.counts["wholesale_prices"] == 1
    first, second, third = result.rows
    assert first["source_key"] == second["source_key"] == "001"
    assert first["primary"] and not second["primary"]
    assert first["values"]["category_path"] == ["Группа", "Подгруппа"]
    assert first["group_codes"] == ["G00", "G01"]
    assert second["values"]["category_path"] == ["Другая группа"]
    assert first["values"]["brand"] is None and first["values"]["mpn"] is None
    assert first["values"]["unit"] == "шт." and first["raw"]["unit"] == "шт"
    assert price_record(first["values"], "price_list")["price_status"] == "on_request"
    commercially = price_record(third["values"], "price_list")
    assert commercially["price_with_vat"] == Decimal("22.5")
    assert commercially["listed_price"] is None and commercially["price_without_vat"] is None
    assert commercially["minimum_order_quantity"] == 3
    assert third["values"]["unit"] == "пог. м"
    assert third["raw"]["retail_price"] == "40"


def test_multi_sheet_columns_and_vertical_merge_stay_bounded(settings, tmp_path):
    book = Workbook()
    first = book.active
    first.title = "Первый"
    second = book.create_sheet("Второй")
    for sheet in (first, second):
        sheet.append(["Код товара", "Название товара", "Категория", "Подгруппа", "Цена"])
    first.append(["001", "Первый", "Краны", "Размер 1", 1])
    first.append(["002", "Второй", None, "Размер 2", 2])
    first.merge_cells("C2:C3")
    first.append(["003", "Третий", None, None, 3])
    first.append(["Код товара", "Название товара", "Категория", "Подгруппа", "Цена"])
    second.append(["004", "Четвёртый", None, None, 4])
    result = parse(settings, tmp_path, book, {"sheets": ["Первый", "Второй"]})
    assert [row["values"]["category_path"] for row in result.rows] == [
        ["Краны", "Размер 1"],
        ["Краны", "Размер 2"],
        [],
        [],
    ]
    assert result.counts["repeated_header_rows"] == 1
    assert result.counts["unique_items"] == 4


def test_auto_header_with_horizontal_context_and_paired_tax_bases(settings, tmp_path):
    book = Workbook()
    sheet = book.active
    sheet.append(["Код", "Наименование", "Цена"])
    sheet.merge_cells("A1:A2")
    sheet.merge_cells("B1:B2")
    sheet.merge_cells("C1:D1")
    sheet["C2"], sheet["D2"] = "с НДС", "без НДС"
    sheet.append(["ABC", "Штуцер", 120, 100])
    result = parse(settings, tmp_path, book, {})
    commercial = price_record(result.rows[0]["values"], "price_list")
    assert commercial["price_with_vat"] == 120
    assert commercial["price_without_vat"] == 100


def test_three_header_levels_explicit_override_and_purchase_tariff(settings, tmp_path):
    book = Workbook()
    sheet = book.active
    sheet["A2"], sheet["B2"], sheet["C2"] = " ITEM\u00a0CODE ", "Description", "Цены"
    sheet.merge_cells("A2:A4")
    sheet.merge_cells("B2:B4")
    sheet.merge_cells("C2:E2")
    sheet["C3"], sheet["D3"], sheet["E3"] = "RETAIL\nPRICE", "Оптовая\u00a0цена", "Тариф (закуп.)"
    sheet["C4"], sheet["D4"], sheet["E4"] = "Цена", "Цена", "Цена"
    sheet.append([3, "Позиция", "901,0001", 720, "68,123456"])
    sheet["A5"].number_format = "000000"
    parsed = parse(settings, tmp_path, book, {"columns": {"purchase_price": "тариф закуп"}})
    row = parsed.rows[0]
    assert row["row"] == 5 and row["source_key"] == "000003"
    assert row["raw"]["retail_price"] == "901,0001"
    assert row["values"]["retail_price"] == "901.0001"
    commercial = price_record(row["values"], "price_list")
    assert commercial["listed_price"] == Decimal("68.123456")
    assert commercial["vat_mode"] == "unknown" and commercial["currency"] is None
    assert commercial["discount_included"] is None and commercial["pack_quantity"] is None


def test_explicit_category_levels_without_codes_reset_between_sheets(settings, tmp_path):
    book = Workbook()
    sheet = book.active
    sheet.title = "Лист А"
    header = ["Наименование", "Код", "Уровень категории", "Цена"]
    sheet.append(header)
    for level in range(1, 7):
        sheet.append([f"Группа {level}", None, level])
    sheet.append(["Позиция без цены", "0001"])
    sheet.append(["Другой раздел", None, 1])
    sheet.append(["Товар", "0002", None, 1])
    other = book.create_sheet("Лист Б")
    other.append(header)
    other.append(["Раздел другого листа", None, 1])
    other.append(["Другая позиция", "0003", None, 2])
    cfg = {
        "categories": {
            "mode": "hierarchical_rows",
            "level_method": "column",
            "group_row_rule": {
                "required_fields": ["name", "category_level"],
                "empty_fields": ["item_code", "listed_price"],
            },
        }
    }
    result = parse(settings, tmp_path, book, cfg)
    assert result.counts["categories"] == 8 and result.counts["max_category_depth"] == 6
    assert result.rows[0]["group_codes"] == [None] * 6
    assert price_record(result.rows[0]["values"], "price_list")["price_status"] == "missing"
    assert result.rows[1]["values"]["category_path"] == ["Другой раздел"]
    assert result.rows[2]["values"]["category_path"] == ["Раздел другого листа"]


@pytest.mark.parametrize("case", ["tariffs", "broken_indent", "unknown_row", "conflicting_ids"])
def test_unsafe_ambiguities_fail_before_publication(settings, tmp_path, case):
    book = Workbook()
    sheet = book.active
    if case == "tariffs":
        sheet.append(["Код", "Наименование", "Розница", "Опт"])
        sheet.append(["A", "Клапан", 2, 1])
        cfg = {}
    else:
        sheet.append(["Код", "Наименование", "Артикул", "Цена"])
        cfg = {
            "categories": {
                "mode": "hierarchical_rows",
                "level_method": "indent",
                "indent_step": 2,
                "code_field": "item_code",
                "group_row_rule": {
                    "required_fields": ["item_code", "name"],
                    "empty_fields": ["article", "listed_price"],
                },
            },
        }
        sheet.append(["G1", "Группа"])
        sheet.append(["A", "Товар", "01", 2])
        if case == "broken_indent":
            sheet["B2"].alignment = Alignment(indent=4)
        elif case == "unknown_row":
            sheet.append(["ORPHAN", None, "01"])
        else:
            sheet.append(["A", "Товар", "01", 3])
    if case == "conflicting_ids":
        result = parse(settings, tmp_path, book, cfg)
        assert result.rows[1]["duplicate_conflict"] and not result.rows[1]["primary"]
    else:
        with pytest.raises(SourceFormatError):
            parse(settings, tmp_path, book, cfg)


@pytest.mark.parametrize(
    "value,expected",
    [
        ("19 октября 2026 г.", "2026-10-19"),
        ("1\u00a0марта\u00a02026 года", "2026-03-01"),
        ("2026-10-19", "2026-10-19"),
        ("19-10-2026", "2026-10-19"),
        ("31 февраля 2026", None),
    ],
)
def test_price_dates(value, expected):
    result = dates(value)
    assert (next(iter(result)).isoformat() if result else None) == expected


def test_profile_schema_fails_early_and_hash_excludes_transport():
    with pytest.raises(ValidationError):
        SourceConfig.model_validate({"sheet": "A", "sheets": ["B"]})
    with pytest.raises(ValidationError):
        SourceConfig.model_validate({"header_row": 4, "header_end_row": 3})
    with pytest.raises(ValidationError):
        SourceConfig.model_validate({"pricing": {"purchase_price_field": "anything"}})
    with pytest.raises(ValidationError):
        SourceConfig.model_validate({"categories": {"mode": "hierarchical_rows"}})
    source = {"kind": "xlsx", "adapter": "generic", "full_catalog": True, "config": profile()}
    a = import_hashes(source, "v2")
    source["url"], source["revision"] = "https://example.org/price.xlsx", 10
    source["config"]["allowed_hosts"] = ["example.org"]
    assert import_hashes(source, "v2") == a
    assert import_hashes(source, "v3")["import_profile_hash"] != a["import_profile_hash"]
    source["config"]["pricing"]["purchase_price_field"] = "retail_price"
    b = import_hashes(source, "v2")
    assert b["import_profile_hash"] != a["import_profile_hash"]
    assert b["key_profile_hash"] == a["key_profile_hash"]


def test_positions_formula_columns_stock_and_hyperlinks(tmp_path, settings):
    from openpyxl import Workbook

    from app.application.source_ports import SourceFormatError
    from app.infrastructure.sources.generic import GenericParser
    from app.presentation.schemas import SourceConfig

    book = Workbook()
    sheet = book.active
    sheet.append(
        [
            "Рубрика",
            "Рубрика",
            "Код для заказа",
            "Наименование товара",
            "Продажная цена",
            "В наличии",
            "Срок поставки, дни",
            "Посмотреть на сайте",
            "Сумма",
        ]
    )
    sheet.append(["Инструмент", None])
    sheet.append(
        [
            "Инструмент",
            "Насосы",
            "0003",
            "Насос",
            "220",
            "Под заказ",
            "Уточнить у менеджера",
            "Перейти",
            "=A3+B3",
        ]
    )
    sheet["H3"].hyperlink = "https://shop.example/products/003#item"
    config = {
        "columns": {"category": "Рубрика", "subcategory": "Рубрика"},
        "column_positions": {"category": "A", "subcategory": "B"},
        "header_row": 1,
        "header_end_row": 1,
        "ignored_columns": ["I"],
        "key_field": "item_code",
        "categories": {
            "mode": "columns",
            "columns": ["category", "subcategory"],
            "skip_category_only": True,
        },
    }
    SourceConfig.model_validate(config)
    path = tmp_path / "test.xlsx"
    parser = GenericParser(settings)

    def parse():
        book.save(path)
        return parser.parse_configured(path, config, lambda *_: None)

    item = parse().rows[0]
    assert (
        item["source_key"] == "0003" and item["values"]["info_url"] == sheet["H3"].hyperlink.target
    )
    assert item["values"]["category_path"] == ["Инструмент", "Насосы"]
    assert item["values"]["available_quantity"] is None and item["values"]["lead_time_days"] is None
    sheet["E3"] = "=1+2"
    with pytest.raises(SourceFormatError, match="формула"):
        parse()
    sheet["E3"] = 230
    sheet["B1"] = "Другая колонка"
    with pytest.raises(SourceFormatError, match="позиции"):
        parse()
    sheet["B1"] = "Рубрика"
    config["ignored_columns"] = ["E", "I"]
    with pytest.raises(SourceFormatError, match="Служебная колонка"):
        parse()
    book.close()
