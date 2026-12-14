# tests/test_ekomera.py
"""Регрессии по шкалам, ценам, комплектам и статусам частичного прайса ЭКОМЕРА."""

import os
from collections import Counter
from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pytest
from openpyxl import Workbook

from app.domain.characteristics import dictionary
from app.domain.pricing import estimate
from app.domain.specification_prices import source_tariffs
from app.domain.specification_quantities import order_units
from app.infrastructure.sources.ekomera import EkomeraParser
from app.presentation.schemas import SourceConfig


def workbook(lines):
    book = Workbook()
    sheet = book.active
    sheet.title = "Лист_1"
    for row in [
        [None, "СК Экомера"],
        [None, "Контакты"],
        [None],
        ["Группа приборов", "Фото", "Прайс"],
        [None, None, "Розничная цена, с НДС", "Персональная цена, с НДС"],
    ]:
        sheet.append(row)
    for level, cells in lines:
        sheet.append(cells)
        sheet.row_dimensions[sheet.max_row].outlineLevel = level
    out = BytesIO()
    book.save(out)
    return out.getvalue()


def parse(settings, path):
    config = SourceConfig(parser="ekomera_xlsx")
    assert not config.structured_only
    return EkomeraParser(settings).parse_configured(
        path, config.model_dump(mode="json", exclude_none=True), lambda *_: None
    )


def facts(row):
    return {f["name"]: (f["value"], f["unit"]) for f in row["raw"]["param"]}


def test_outline_prices_and_explicit_withdrawal(tmp_path, settings):
    p = tmp_path / "source.xlsx"
    p.write_bytes(
        workbook(
            [
                (0, ["Манометры"]),
                (1, ["радиальные"]),
                (2, [r"G1\4"]),
                (3, ["К-1", "выведен Манометр Экомера МД93-63мм -60...60кПа", 9, 10]),
                (0, ["Комплектующие"]),
                (1, ["П-2", "Прокладки медные, 10*5*2 мм (10 шт)", 155]),
                (1, ["П-3", "Гильза без цены"]),
            ]
        )
    )
    old, pack, empty = parse(settings, p).rows
    assert facts(old)["Присоединительная резьба"] == ("G1/4", None)
    assert facts(old)["Нижний предел измерения давления"] == ("-60", "кПа")
    assert old["values"]["is_available_in_source"] is False
    assert old["raw"]["name"].startswith("выведен") and old["values"]["name"].startswith("Манометр")
    assert old["values"]["category_path"] == ["Манометры", "радиальные", r"G1\4"]
    assert pack["values"]["category_path"] == [
        "Комплектующие"
    ] and "Присоединительная резьба" not in facts(pack)
    assert pack["values"]["purchase_price"] is None and empty["values"]["retail_price"] is None
    ctx = {"tax_comparison_mode": "with_vat"}
    for row, expected, field in ((old, 10, "price_with_vat"), (pack, 155, "retail_price")):
        offer = {**row["values"], **row["pricing"], "source_terms": row["raw"]["source_terms"]}
        t, _, _, _ = source_tariffs(offer, ctx)
        assert t.amount == expected and t.field == field and t.comparable and t.rate is None
        if row is old:
            assert source_tariffs(offer, {**ctx, "organization_guid": "another"})[0].amount == 9
        else:
            for qty, u, total in ((1, "шт.", "15.50"), (11, "шт.", "170.50"), (1, "упак.", "155")):
                units = order_units({"quantity": qty, "unit": u}, offer)
                assert units.price_factor * units.quantity * t.amount == Decimal(total)
    assert set(empty["values"]["price_flags"].values()) == {"missing"}


def test_allocation_uses_document_tariff_only_in_scope():
    offer = dict(
        source_terms={"personal_price_without_recipient": True},
        currency="RUB",
        vat_mode="included",
        retail_price=Decimal(9),
        price_with_vat=Decimal(10),
        price_quantity=1,
        price_unit="шт.",
        product_unit="шт.",
        purchase_price_field="purchase_price",
    )
    ctx = dict(date=date.today(), comparison_currency="RUB", tax_comparison_mode="with_vat")
    assert estimate(Decimal(1), "шт.", offer, ctx, [])["goods_total"] == 10
    public = estimate(Decimal(1), "шт.", offer, {**ctx, "contract_guid": "another"}, [])
    assert public["goods_total"] == 9 and public["commercial_price_type"] == "retail_price"


def test_original_ekomera_controls(settings):
    path = Path(os.getenv("PPC_TEST_EKOMERA_FILE", "examples/price_ekomera.xlsx"))
    if not path.is_file():
        pytest.skip("Оригинал ЭКОМЕРА не предоставлен")
    doc = parse(settings, path)
    rows = {r["source_key"]: r for r in doc.rows}
    assert doc.price_date is None and len(rows) == len(doc.rows) == 509
    assert len(doc.groups) == 87 and Counter(
        r["values"]["category_path"][0] for r in rows.values()
    ) == {
        "Краны": 7,
        "Манометры": 424,
        "Преобразователи давления": 10,
        "Реле давления": 10,
        "Термометры": 58,
    }
    for key, amount in {
        "priced_rows": 505,
        "retail_prices": 505,
        "purchase_prices": 479,
        "retail_only": 26,
        "withdrawn": 10,
        "active_priced": 495,
        "active_personal": 469,
        "missing_prices": 4,
        "personal_above_retail": 1,
        "packages": 2,
    }.items():
        assert doc.counts[key] == amount
    for article, retail, personal in (
        ("КТХ-GF-GF", 711, 505),
        ("Э-ВИ-G1/2", 2369, 1990),
        ("Э-КК-G1/2", 1391, 870),
        ("БВ-30", 160, 95),
        ("ПМ-10-5-2", 155, None),
        ("ПФ-18-7-2", 9, 10),
        ("ПЛ-G1/2F-G1/4M", 320, 190),
        ("МРС-88-G", 6592, 3970),
        ("РС38-G1/2-42mm", None, None),
        ("КТ-1/4F-1/2G-1", 855, 515),
        ("КМ-100-G-10кПа", 3129, 2465),
        ("КВ-100-G-(-10...0)кПа", 3129, 2465),
        ("КМВ-100-G-(-60...60)кПа", 4481, 2865),
        ("МД02-100-G-1,6МПа", 1041, 605),
        ("МД02-100-G-10-ЭИ", 721, 400),
        ("МД02Э-100-G-0,6МПа", 2730, 1460),
        ("МД90-100-G-0,6МПа", 4893, 3240),
        ("МД93-100-G-25МПа", 2936, 1750),
        ("РС1,5-М-0,6", 12669, None),
        ("МД04-80-G-0,6МПа-120-L-40-ОИ", 1597, 1055),
        ("Э-ПД-И-0,6-G", 6170, 4010),
        ("Э-РД-0,6МПа-G1/4", 1651, 1170),
        ("БТ-1-100-120С-L100", 1103, 545),
        ("БТ-1-100-120С-L100-РИ", 1744, 1320),
        ("ГТ-Н-M-G-L100", 899, 570),
    ):
        v = rows[article]["values"]
        assert (v["retail_price"], v["purchase_price"]) == tuple(
            str(n) if n is not None else None for n in (retail, personal)
        )
        assert v["mpn"] == article
    for article, label, value, unit in (
        ("КТХ-GF-MF", "Второе присоединение", "M20×1,5 внутр.", None),
        ("БВ-30", "Длина", "30", "мм"),
        ("ПЛ-G1/2F-G1/4M", "Второе присоединение", "G1/4 наруж.", None),
        ("КТ-1/4F-1/2G-1", "Длина", "1", "м"),
        ("КМ-100-G-10кПа", "Диапазон измерения давления", "0–10", "кПа"),
        ("МД02-100-G-0,4МПа-ЭИ", "Дополнительная шкала давления", "0–4", "бар"),
        ("МД02Э-100-G-0,6МПа", "Электроконтактное исполнение", "да", None),
        ("МД90-100-G-0,6МПа", "Возможность гидрозаполнения", "да", None),
        ("МД93-100-G-25МПа", "Гидрозаполнение", "да", None),
        ("МД93-63-M-0,6МПа-ОИ-ПФ", "Присоединительная резьба", "M12×1,5", None),
        ("РС1,5-М-0,6", "Модель манометра", "МД90", None),
        ("МД04-80-G-0,6МПа-120-L-40-ОИ", "Длина измерительного элемента", "40", "мм"),
        ("Э-ПД-И-0,6-G", "Диапазон измерения давления", "0–0.6", "МПа"),
        ("Э-РД-0,6МПа-G1/4", "Диапазон дифференциала", "0.6–4", None),
        ("БТ-1-100-40...60С-L60", "Min измеряемая температура", "-40", "°C"),
        ("БТ-1-63-120С", "Max измеряемая температура", "120", "°C"),
        ("ГТ-Н-M-G-L100", "Материал", "коррозионностойкая сталь", None),
    ):
        assert facts(rows[article])[label] == (value, unit)
    assert "Min измеряемая температура" not in facts(rows["БТ-1-63-120С"])
    assert "Гидрозаполнение" not in facts(rows["МД90-100-G-0,6МПа"])
    assert not any(
        dictionary().normalized(k, v, u or "")[3]
        for row in doc.rows
        for k, (v, u) in facts(row).items()
    )
