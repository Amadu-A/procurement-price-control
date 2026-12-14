# tests/test_impuls.py
"""Регрессии по персональным ценам, иерархии, единицам и идентификаторам Excel."""

import os
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from openpyxl import Workbook

from app.application.source_ports import SourceFormatError
from app.domain.characteristics import dictionary
from app.domain.pricing import applies, commercial_quantity
from app.domain.product_identity import Evidence
from app.domain.specification_quantities import PriceUnavailable, order_units
from app.infrastructure.database.product_identity import Item, make_plan
from app.infrastructure.sources.impuls import ImpulsParser, original_currency
from app.infrastructure.sources.impuls_facts import brand_of, sale_terms
from app.infrastructure.sources.santech.rules import identifier
from app.presentation.schemas import SourceConfig


def parse(path, settings):
    config = SourceConfig(parser="impuls_personal_price")
    assert not config.structured_only
    return ImpulsParser(settings).parse_configured(
        path, config.model_dump(exclude_none=True), lambda *_: None
    )


def workbook(path, *, recipient=True, rub=44131.10):
    book = Workbook()
    sheet = book.active
    sheet.title = "TDSheet"
    sheet.append(["Персональный прайс на 02.07.2026 9:27:34"])
    if recipient:
        sheet.append(["Контрагент:", None, "Получатель А"])
    sheet.append(["Договор:", None, "Условие предоплаты"])
    sheet.append(["Курсы валют: EUR 89,1754, USD 78,2652"])
    sheet.append(
        [
            "Код",
            None,
            None,
            "Артикул",
            None,
            "Номенклатура",
            None,
            None,
            "Цена персональная (вал)",
            "Цена персональная (руб)",
        ]
    )
    for category, level in (("Программа А", 0), ("Раздел А", 1)):
        sheet.append([None] * 5 + [category])
        sheet.row_dimensions[sheet.max_row].outlineLevel = level
    sheet.append(
        [
            " 00-01X ",
            None,
            None,
            45,
            None,
            "Водонагреватель Wester со змеевиком",
            None,
            None,
            494.88,
            rub,
        ]
    )
    sheet.cell(sheet.max_row, 4).number_format = '000"ME750"'
    sheet.append([None] * 5 + ["Программа Б"])
    sheet.append(["00-01", None, None, "Акватек", None, "Кольцо для горловины", None, None, 50, 50])
    sheet.append(["00-02", None, None, None, None, "Комплект", None, None, None, "по запросу"])
    book.save(path)


def test_personal_import_handles_rounding_raw_codes_and_groups(tmp_path, settings):
    path = tmp_path / "example.xlsx"
    workbook(path)
    doc = parse(path, settings)
    assert doc.price_date == date(2026, 7, 2)
    a, b, empty = doc.rows
    assert a["values"]["category_path"] == ["Программа А", "Раздел А"]
    assert b["values"]["category_path"] == ["Программа Б"]
    assert (a["source_key"], b["source_key"]) == ("00-01X", "00-01")
    assert a["raw"]["excel_identifiers"]["article"]["display"] == a["values"]["mpn"] == "045ME750"
    terms = a["raw"]["source_terms"]
    assert (
        terms["original_price"],
        terms["original_currency"],
        terms["exchange_rate"],
        terms["rub_price"],
    ) == ("494.88", "EUR", "89.1754", "44131.10")
    assert (
        terms["personal_recipient"] == "Получатель А"
        and terms["contract_name"] == "Условие предоплаты"
    )
    assert a["values"]["listed_price"] == "44131.10" and a["values"].get("retail_price") is None
    assert a["values"]["vat_mode"] == "unknown"
    assert b["values"]["mpn"] is None and b["values"]["article"] == "Акватек"
    assert not Evidence.from_values(b["values"]).codes
    assert empty["values"]["mpn"] is None and empty["values"]["price_flags"] == {
        "listed_price": "on_request"
    }
    assert applies({"source_terms": terms}, {}, doc.price_date)
    assert not applies({"source_terms": terms}, {"organization_guid": uuid4()}, doc.price_date)
    workbook(path, recipient=False)
    with pytest.raises(SourceFormatError, match="получатель"):
        parse(path, settings)


def test_unknown_currency_masks_and_package_evidence():
    assert original_currency(Decimal("1"), Decimal("1"), {"RUB": "1", "OTHER": "1.001"}) is None
    assert original_currency(Decimal("10"), Decimal("11"), {"RUB": "1"}) is None
    assert identifier(SimpleNamespace(value=7, number_format='"AB-"000"X"')) == "AB-007X"
    assert identifier(SimpleNamespace(value=12, number_format='0.00" кг"')) == "12"
    assert (
        brand_of(
            "Группа быстрого монтажа с насосом циркуляционным Grundfos", ["Группы Wester"], None
        )
        == "Wester"
    )
    assert brand_of("Теплоноситель DIXIS", ["Теплоноситель NIXIEGEL"], None) == "DIXIS"
    assert sale_terms("Сорбент ( 1 л ) (мешок 17 кг/28,3л)") == ("л", "28.3", "л")
    assert sale_terms("Смола (1 л.) (25л/мешок)") == ("л", "25", "л")
    assert sale_terms("Смола (1 л.) (25L/Bag)") == ("л", "25", "л")
    assert sale_terms("Трос (1 м.) (бухта 250 м.)") == ("м", "250", "м")
    assert sale_terms("Труба (в упаковке 22 м.)") == (None, "22", "м")
    assert sale_terms("Трубка (в упаковке132 м.)") == (None, "132", "м")
    assert sale_terms("Зажимы (100 шт.)") == (None, "100", "шт.")
    assert sale_terms("Мат (1 м²)")[0] == "м²"
    offer = dict(
        source_terms={"pack_informational": True},
        pack_quantity=Decimal("28.3"),
        price_unit="л",
        price_quantity=1,
    )
    assert (
        order_units({"quantity": "2", "unit": "л"}, offer).actual
        == commercial_quantity(Decimal(2), offer)
        == 2
    )
    with pytest.raises(PriceUnavailable):
        order_units({"quantity": "2", "unit": "шт."}, offer)


def test_partial_import_preserves_other_offers_and_reuses_only_one_incumbent():
    supplier = uuid4()
    source = {"supplier_id": supplier, "config": {"parser": "impuls_personal_price"}}
    old = [uuid4() for _ in range(5)]
    cards = {pid: {"created_at": date.today(), "attributes": {}} for pid in old}

    def item(code):
        return {"name": "Клапан " + code, "article": code, "mpn": code, "brand": "Завод"}

    entries = {}
    for pid, code in zip(
        [*old, old[3]], ["A-01", "A-01", "B-01", "C-01", "D-01", "E-01"], strict=True
    ):
        entries[uuid4(), code] = Item(pid, uuid4(), uuid4(), item(code))
    incoming = [((supplier, code), item(code), {}) for code in ("A-01", "B-01", "C-01")]
    plan = make_plan(cards, entries, incoming, source, {}, {}, set(), set(), [])
    assert not plan.moves and not plan.redirects
    assert plan.targets[supplier, "B-01"] == old[2]
    assert plan.targets[supplier, "A-01"] not in old and plan.targets[supplier, "C-01"] not in old
    assert old[4] not in plan.cards


def test_original_personal_price(settings):
    path = Path(os.environ.get("PPC_TEST_IMPULS_FILE", "examples/wester_price_02_07_2026.xlsx"))
    if not path.is_file():
        pytest.skip("Исходный коммерческий прайс отсутствует в данном окружении")
    doc = parse(path, settings)
    rows = {r["source_key"]: r for r in doc.rows}
    assert len(rows) == doc.counts["product_rows"] == doc.counts["priced_rows"] == 1515
    assert doc.counts["categories"] == 39 and doc.counts["max_category_depth"] == 4
    assert sorted(Counter(r["values"]["category_path"][0] for r in rows.values()).values()) == [
        128,
        1387,
    ]
    sections = Counter(r["values"]["category_path"][1] for r in rows.values())
    assert sorted(sections.values()) == sorted(
        [3, 23, 74, 13, 16, 18, 22, 78, 84, 174, 65, 38, 7, 418, 43, 10, 213, 5, 79, 4, 128]
    )
    assert doc.counts["original_currencies"] == {"RUB": 911, "EUR": 88, "USD": 482, "CNY": 34}
    articles = Counter(r["values"]["article"] for r in rows.values())
    assert articles.pop(None) == 177
    assert (len(articles), sum(v > 1 for v in articles.values()), articles["Акватек"]) == (
        1303,
        16,
        19,
    )
    assert doc.counts["formatted_articles"] == 15
    a = rows["0-14-3018X"]
    assert a["values"]["article"] == "999ME750"
    assert {("Объем бака", "500"), ("Диаметр горловины", "159")} <= {
        (p["name"], p["value"]) for p in a["raw"]["param"]
    }
    for code, price in (
        ("0-02-0010", "44131.10"),
        ("0-04-3200", "1301.71"),
        ("0-18-0871", "5231.80"),
    ):
        assert rows[code]["values"]["listed_price"] == price
    whz = [r["values"]["variant"] for r in rows.values() if r["values"]["article"] == "WHZ100"]
    assert len(set(whz)) == 4
    assert ("Резьба", "1/2″ ВР") in {
        (p["name"], p["value"]) for p in rows["0-04-3200"]["raw"]["param"]
    }
    for r in rows.values():
        for p in r["raw"]["param"]:
            assert not dictionary().normalized(p["name"], p["value"], p["unit"] or "")[3], p
