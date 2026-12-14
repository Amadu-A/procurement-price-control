# tests/test_imp_pumps.py
"""Синтетический прайс с независимыми условиями, скрытыми строками и кэшем Excel."""

from datetime import date
from decimal import Decimal
from io import BytesIO
from zipfile import ZipFile

import pytest
from lxml import etree
from openpyxl import Workbook

from app.application.source_ports import SourceFormatError
from app.composition.container import Container
from app.domain.specification_prices import price_offer
from app.domain.specification_quantities import PriceUnavailable
from app.infrastructure.database.imports import price_record
from app.presentation.schemas import SourceConfig

PROFILE = {"parser": "imp_pumps"}
NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def book(*, rate=81, discount=0.25, vat=20, caches=None, wrong_formula=False, wrong_header=False):
    data = Workbook()
    sheet = data.active
    sheet.title = "Расчёт"
    sheet["E2"] = "Курс"
    sheet["F2"] = rate
    sheet["G2"] = date(2025, 5, 9)
    sheet["E3"] = "Скидка"
    sheet["F3"] = discount
    sheet.append(
        [
            "Артикул",
            "Наименование",
            "Единица измерения",
            f"Цена с НДС {vat}%, ЕВРО с 04.03.2025г",
            "Комментарии",
            None,
            "Аналоги старых серий",
            "В рублях",
            "Без НДС",
            "Розница" if wrong_header else "Со скидкой",
        ]
    )
    sheet.append(list(range(1, 11)))
    for n, (code, name, unit, price, comment, old, note) in enumerate(
        [
            (9876543210, "NMT TEST 1/5-100", "штука", 100.8, "по запросу", 444000, "NMT TEST OLD"),
            (
                "SET-1RU",
                "Винтовое соединение G 2",
                "комплект",
                8,
                "на складе или 5 недель",
                None,
                None,
            ),
            ("Z-10", "CL TEST 10", "штука", 0, "временно не поставляется", None, None),
            (
                "Z-20",
                "CL TEST 20",
                "штука",
                "См Акция с 12.02.2025г",
                "снят с производства",
                None,
                None,
            ),
            (
                "CL 100-50/4/1.0Z",
                "CL 100-50/4/1.0Z",
                "штука",
                "по запросу",
                "по запросу",
                None,
                "новая модель",
            ),
            ("NONE", "Без цены", "штука", None, None, None, None),
            ("9876543210-1", "NMT TEST 1/5-100", "штука", 100.8, "по запросу", None, None),
            ("BL-10", "BL1-5R 0,55kW 1x230V 50Hz", "штука", 81, None, None, None),
        ],
        6,
    ):
        sheet.append(
            [
                code,
                name,
                unit,
                price,
                comment,
                old,
                note,
                f"=D{n}*$F$2",
                f"=H{n}/{1 + Decimal(vat) / 100}",
                f"=I{n}-(I{n}*$F$3)",
            ]
        )
    sheet.auto_filter.ref = "A5:J13"
    sheet.row_dimensions[6].hidden = True
    sheet.row_dimensions[8].hidden = True
    if wrong_formula:
        sheet["J6"] = "=I6*$F$3"
    raw = BytesIO()
    data.save(raw)
    data.close()
    if not caches:
        return raw.getvalue()
    output = BytesIO()
    with ZipFile(raw) as source, ZipFile(output, "w") as archive:
        for path in source.namelist():
            content = source.read(path)
            if path == "xl/worksheets/sheet1.xml":
                tree = etree.fromstring(content)
                for coord, value in caches.items():
                    cell = tree.find(f".//{NS}c[@r='{coord}']")
                    if str(value).startswith("#"):
                        cell.set("t", "e")
                    cell.find(NS + "v").text = str(value)
                content = etree.tostring(tree)
            archive.writestr(path, content)
    return output.getvalue()


def parse(settings, tmp_path, **options):
    path = tmp_path / "иной файл.xlsx"
    path.write_bytes(book(**options))
    return Container(settings).import_price.parse(
        path, dict(adapter="generic", kind="xlsx", config=PROFILE), lambda *_: None
    )


def test_hidden_formulas_old_codes_and_delivery(settings, tmp_path):
    doc = parse(settings, tmp_path, caches={"H6": 8164.8, "I6": 6804, "J6": 5103, "J9": "#VALUE!"})
    assert not SourceConfig(**PROFILE).structured_only
    assert doc.price_date == date(2025, 3, 4)
    assert doc.counts["header_cells"]["G2"].startswith("2025-05-09")
    assert doc.counts["product_rows"] == doc.counts["unique_items"] == 8
    assert doc.counts["hidden_rows"] == 2 and doc.counts["priced_rows"] == 4
    rows = list(doc.rows)
    pump, part, zero, promo, request, missing, other, motor = rows
    assert pump["raw"]["hidden"] and pump["row"] == 6 and pump["sheet"] == "Расчёт"
    assert (
        pump["raw"]["source_cells"]["J"] == "=I6-(I6*$F$3)"
        and pump["raw"]["formula_cache"]["J"] == 5103
    )
    assert pump["source_key"] == pump["values"]["article"] == "9876543210"
    assert (
        pump["raw"]["old_series_code"] == "444000"
        and pump["raw"]["old_series_note"] == "NMT TEST OLD"
    )
    assert (
        pump["values"]["name"] == other["values"]["name"] and other["source_key"] == "9876543210-1"
    )
    assert pump["values"]["delivery_terms"] == "по запросу" and not pump["values"].get(
        "available_quantity"
    )
    assert (
        part["source_key"] == "SET-1RU"
        and part["values"]["unit"] == part["values"]["price_unit"] == "компл."
    )
    assert part["values"]["category_path"][1] == "Комплектующие"
    assert request["source_key"] == "CL 100-50/4/1.0Z"
    assert promo["raw"]["formula_cache"]["J"] == "#VALUE!"
    assert [r["raw"]["price_state"] for r in (zero, promo, request, missing)] == [
        "zero",
        "promotion",
        "on_request",
        "missing",
    ]
    for row in (zero, promo, request, missing):
        record = price_record(row["values"], "price_list")
        assert (
            record["price_with_vat"]
            is record["price_without_vat"]
            is record["listed_price"]
            is None
        )
        with pytest.raises(PriceUnavailable):
            calculate(row, "with_vat")
    facts = {p["name"]: (p["value"], p["unit"]) for p in motor["raw"]["param"]}
    assert facts["Мощность"] == ("0.55", "кВт") and facts["Напряжение питания"] == ("230", "В")
    assert facts["Частота питающей сети"] == ("50", "Гц")


def calculate(row, mode):
    offer = price_record(row["values"], "price_list")
    offer.update(
        source_terms=row["raw"]["source_terms"],
        purchase_price_field=row["pricing"]["purchase_price_field"],
        supplier_name="Пример",
        offer_id=1,
        supplier_id=1,
        offer_version_id=1,
        price_date=date(2025, 3, 4),
    )
    return price_offer(
        dict(row_id=1, unit=row["values"]["unit"], quantity="1"),
        offer,
        [],
        dict(date=date(2025, 4, 1), comparison_currency="RUB", tax_comparison_mode=mode),
    )


def test_purchase_tax_basis_and_changes_without_cache(settings, tmp_path):
    doc = parse(settings, tmp_path)
    assert doc.counts["missing_caches"] == 24
    row = list(doc.rows)[0]
    terms = row["raw"]["source_terms"]
    assert terms["exchange_rate"] == "81" and terms["discount_percent"] == "25"
    assert terms["base_with_vat_rub"] == "8164.80" and terms["base_without_vat_rub"] == "6804.00"
    assert terms["original_price"] == "100.8" and row["values"]["vat_rate"] == "20"
    for mode, total in (("with_vat", "6123.60"), ("without_vat", "5103.00")):
        result = calculate(row, mode)
        assert (
            result["total"] == total
            and result["retail_price"] is None
            and result["price_type"] == "base"
        )
        assert result["discount_percent"] == "25" and result["vat_comparable"]
    next_row = list(parse(settings, tmp_path, rate=96, discount=0.1, vat=12).rows)[0]
    assert next_row["source_key"] == row["source_key"]
    assert calculate(next_row, "with_vat")["total"] == "8709.12"
    assert calculate(next_row, "without_vat")["total"] == "7776.00"


@pytest.mark.parametrize(
    "options",
    [
        dict(caches={"J6": 5104}),
        dict(caches={"I6": 1}),
        dict(caches={"H6": 7}),
        dict(wrong_formula=True),
        dict(wrong_header=True),
        dict(discount=1),
        dict(rate=0),
        dict(caches={"J8": 3}),
    ],
)
def test_bad_cache_formula_or_terms_are_not_published(settings, tmp_path, options):
    with pytest.raises(SourceFormatError):
        parse(settings, tmp_path, **options)
