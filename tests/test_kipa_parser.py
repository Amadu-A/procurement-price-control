# tests/test_kipa_parser.py
"""Состав комплекта, идентичность моделей, условия цены и разбор характеристик КИПА."""

from decimal import Decimal

import pytest

from app.application.source_ports import SourceFormatError
from app.domain.specification_prices import PriceUnavailable, price_offer
from app.infrastructure.sources.kipa import KipaParser
from tests.kipa_books import TABS, kipa_workbook
from tests.test_cbr_rates import CTX, pump, query, snap


@pytest.fixture
def parser(settings):
    return KipaParser(settings)


def parse(parser, tmp_path, book, part=None):
    path = tmp_path / "source.xlsx"
    book.save(path)
    config = {"kipa_part": part} if part else {}
    return parser.parse_configured(path, config, lambda *_: None)


def test_kipa_one_set_and_four_parts(parser, tmp_path):
    book = kipa_workbook()
    book.move_sheet("МНВ", offset=2)
    manual = parse(parser, tmp_path, book)
    parts = {}
    for code in reversed(TABS):
        single = kipa_workbook(code)
        single.active.title = "Лист1"
        parts[code] = parse(parser, tmp_path, single, code)
    combined = parser.combine(parts)
    assert combined.counts == manual.counts
    assert combined.counts["kipa_series"] == {"ЦНК": 1, "МНВ": 1, "МНВН": 1, "ИНЛ": 1, "ИНК": 1}
    assert combined.counts["structured_only"] and combined.counts["categories"] == 8
    assert combined.price_date is manual.price_date is None
    expected = {r["source_key"]: r["values"] for r in manual.rows}
    assert {r["source_key"]: r["values"] for r in combined.rows} == expected
    for row in combined.rows:
        raw = row["raw"]
        assert row["sheet"] == raw["sheet"] == "Лист1"
        assert raw["kipa_part"] in TABS and raw["kipa"] and raw["unit"] == "шт"
        assert raw["param_sources"].keys() == {p["name"] for p in raw["param"]}
        assert raw["source_terms"] == {"single_gross_price": True}
        assert row["source_details"] == dict(
            profile="kipa_xlsx", name=row["values"]["name"], params=raw["param"]
        )
    with pytest.raises(SourceFormatError, match="комплект"):
        parser.combine({"MNV": parts["MNV"]})
    with pytest.raises(SourceFormatError, match="ИНЛ"):
        parser.combine(dict(parts, INL=parts["INK"]))


def test_kipa_facts(parser, tmp_path):
    rows = parse(parser, tmp_path, kipa_workbook(price=563)).rows
    wet, iron, steel, inline, _ = rows
    assert wet["values"]["name"] == (
        "ТРЕХСКОРОСТНЫЕ ЦИРКУЛЯЦИОННЫЕ НАСОСЫ С МОКРЫМ РОТОРОМ, ЦНК2-1, DN25, "
        "1×220 В, 50 Гц, 80/90/100 Вт, макс. расход 2/3/4 м³/ч, макс. напор 3/4/5 м"
    )
    assert wet["raw"]["columns"]["C"] == " DN25"
    assert wet["raw"]["param_sources"]["Максимальный расход по режимам"] == "ЦНК!F6"
    assert wet["raw"]["price_cell"] == "H6"
    assert [tuple(p["value"] for p in m.values()) for m in wet["raw"]["modes"]] == [
        ("80", "2", "3"),
        ("90", "3", "4"),
        ("100", "4", "5"),
    ]
    assert iron["values"]["name"].endswith("ном. напор 5,5 м, чугун")
    assert steel["values"]["name"].endswith("ном. напор 5,5 м, нержавеющая сталь")
    assert steel["values"]["model"] == steel["source_key"] == steel["values"]["mpn"] == "МНВН2-10"
    assert steel["raw"]["price_cell"] == "I7"
    assert inline["values"]["name"] == (
        "ЛИНЕЙНЫЕ ЦИРКУЛЯЦИОННЫЕ НАСОСЫ, ИНК2-8/2, DN40, 380 В, 50 Гц, 1,1 кВт, "
        "ном. расход 10 м³/ч, ном. напор 5 м, 2900 об/мин"
    )


def test_kipa_cbr(parser, tmp_path):
    wet = parse(parser, tmp_path, kipa_workbook(price=563)).rows[0]
    source = wet["values"]
    amount = Decimal(source["listed_price"])
    offer = pump(
        listed_price=amount,
        price_with_vat=amount,
        cbr_rate=snap("82.0458"),
        currency=source["currency"],
        vat_mode=source["vat_mode"],
        vat_rate=None,
        source_terms=wet["raw"]["source_terms"],
    )
    line = query(source["name"], source["mpn"], source["brand"])
    quote = price_offer(line, offer, [], CTX)
    assert quote["purchase_price"] == "46191.79" and quote["total"] == "92383.58"
    assert quote["valuation"]["rule"] == "kipa" and quote["order_allowed"] is False
    assert price_offer(line, dict(offer, cbr_rate=snap("90")), [], CTX)["total"] == "101340.00"
    with pytest.raises(PriceUnavailable):
        price_offer(line, dict(offer, cbr_rate=snap(None)), [], CTX)


@pytest.mark.parametrize("title", ["ЦНК", "МНВ", "ИНК", "ИНЛ"])
def test_kipa_missing_or_hidden_sheet(parser, tmp_path, title):
    book = kipa_workbook()
    book[title].sheet_state = "hidden"
    with pytest.raises(SourceFormatError, match="скрытый"):
        parse(parser, tmp_path, book)
    book.remove(book[title])
    with pytest.raises(SourceFormatError, match=f"Нет листа {title}"):
        parse(parser, tmp_path, book)


def test_kipa_incomplete_section_and_extra_block(parser, tmp_path):
    with pytest.raises(SourceFormatError, match="Нет листа"):
        parse(parser, tmp_path, kipa_workbook("INL"))
    with pytest.raises(SourceFormatError, match="неожиданный раздел"):
        parse(parser, tmp_path, kipa_workbook("INK"), "INL")
    for title in ["МНВ", "ИНЛ"]:
        book = kipa_workbook()
        book[title].delete_rows(6)
        with pytest.raises(SourceFormatError, match="ожидаются серии"):
            parse(parser, tmp_path, book)
    book = kipa_workbook()
    book.copy_worksheet(book["ЦНК"])
    with pytest.raises(SourceFormatError, match="повторён раздел"):
        parse(parser, tmp_path, book)
    book = kipa_workbook()
    book["ИНЛ"]["B8"] = "Модель"
    with pytest.raises(SourceFormatError, match="одна таблица"):
        parse(parser, tmp_path, book)


@pytest.mark.parametrize(
    "tab,cell,value",
    [
        ("ЦНК", "H5", "EUR с НДС"),
        ("МНВ", "I5", "USD без НДС"),
        ("ИНЛ", "H5", "об/с"),
        ("ЦНК", "E5", "кВт"),
        ("МНВ", "C5", "дюйм"),
        ("МНВ", "B7", "МНВ2-15"),
        ("ЦНК", "F6", "5/8"),
        ("ИНЛ", "I6", None),
        ("ИНК", "C2", "Другое оборудование"),
        ("ИНК", "B6", "ИНЛ2-5/2"),
        ("ИНК", "B3", "Код"),
        ("ИНК", "A2", "ИНЛ"),
        ("ИНК", "G3", "Максимальный напор"),
        ("ИНК", "D6", "380"),
        ("ЦНК", "D6", "2х220В / 50Гц"),
    ],
)
def test_kipa_malformed_tables(parser, tmp_path, tab, cell, value):
    book = kipa_workbook()
    book[tab][cell] = value
    with pytest.raises(SourceFormatError):
        parse(parser, tmp_path, book)


def test_kipa_price_and_technical_conflict(parser, tmp_path):
    book = kipa_workbook()
    sheet = book["ИНЛ"]
    sheet.append([c.value for c in sheet[6]])
    doc = parse(parser, tmp_path, book)
    assert doc.counts["repeat_rows"] == 1 and not doc.issues
    assert doc.counts["kipa_series"]["ИНЛ"] == 1
    assert [r["primary"] for r in doc.rows[-2:]] == [True, False]
    sheet["I7"] = 101
    doc = parse(parser, tmp_path, book)
    assert len(doc.issues) == 2
    for row in doc.rows[-2:]:
        assert row["values"]["listed_price"] is None
        assert "I6" in row["raw"]["source_terms"]["price_status_label"]
    assert [r["raw"]["columns"]["I"] for r in doc.rows[-2:]] == [100, 101]
    sheet["I7"] = 100
    sheet["H7"] = "985 об/мин"
    doc = parse(parser, tmp_path, book)
    for row in doc.rows[-2:]:
        assert row["values"]["listed_price"] is None
        assert "Частота вращения" not in {p["name"] for p in row["source_details"]["params"]}
