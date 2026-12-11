# tests/test_krats.py
"""Регрессии по мембранным бакам, трём исходным ценам и частичной серии KRATS."""

import os
from collections import Counter
from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import Workbook

from app.application.source_ports import SourceFormatError
from app.domain.characteristics import dictionary
from app.domain.specification_prices import money
from app.infrastructure.database.catalog import price_options, quote
from app.infrastructure.sources.krats import KratsParser
from app.presentation.schemas import SourceConfig
from app.presentation.web import money as display_money


def config():
    return SourceConfig(
        parser="krats_membrane_tanks",
        commercial={"currency": "RUB", "vat_mode": "unknown", "vat_rate": "22", "unit": "шт"},
        pricing={"purchase_price_field": "purchase_price"},
    ).model_dump(mode="json", exclude_none=True)


def parse(settings, path):
    return KratsParser(settings).parse_configured(path, config(), lambda *_: None)


def workbook(path, *, dealer=101.125, moc=105, duplicate=False):
    book = Workbook()
    sheet = book.active
    sheet.title = "Мембранные баки"
    sheet.append(["Расширительные баки для отопления"])
    sheet.merge_cells("A1:C1")
    # Порядок отличается от исходной книги. Служебные формулы и фото не участвуют.
    headers = [
        "Манометр",
        "Артикул",
        "Дилер",
        "Номенклатура",
        "Сист. соед.",
        "РРЦ",
        "Макс. рабочее давление, бар",
        "МОЦ",
        "Сумма, руб",
    ]
    sheet.append(headers)
    sheet.append(
        ["-", "ZB-0008-LO", dealer, "Расширительный бак 8л", 'G 3/4" M', 150, 6, moc, "=0"]
    )
    sheet.append(["Итого по заказу", None, None, None, None, None, None, None, "=I3"])
    sheet.append(["Расширительные баки для водоснабжения"])
    sheet.append(headers)
    sheet.append(
        [
            "Да",
            "ZB-0008-LO" if duplicate else "ZC-0010-00",
            "под заказ",
            "Гидроаккумулятор 10л (ножки S) горизонтальный с площадкой",
            'G 2-1/2" M',
            "под заказ",
            10,
            "под заказ",
            0,
        ]
    )
    book.save(path)


def test_tank_profile_keeps_tariffs_and_ignores_order_cells(tmp_path, settings):
    p = tmp_path / "Баки.xlsx"
    workbook(p)
    result = parse(settings, p)
    assert config()["structured_only"] and result.price_date is None
    assert (
        result.counts["categories"],
        result.counts["purchase_prices"],
        result.counts["on_request"],
    ) == (2, 1, 1)
    first, second = result.rows
    values = first["values"]
    assert values["article"] == values["mpn"] == first["source_key"] == "ZB-0008-LO"
    assert values["brand"] == "KRATS" and values.get("manufacturer") is None
    assert values["price_with_vat"] is None and values["price_without_vat"] is None
    terms = first["raw"]["source_terms"]
    assert terms["original_prices"] == {"Дилер": "101.125", "МОЦ": "105", "РРЦ": "150"}
    prices = price_options({**values, "source_terms": terms})
    assert [(p["label"], display_money(p["amount"])) for p in prices] == [
        ("Дилерская цена", "101,13"),
        ("РРЦ", "150,00"),
        ("МОЦ", "105,00"),
    ]
    assert "Включение НДС не указано" in prices[0]["note"]
    assert second["values"]["price_flags"] == {"listed_price": "on_request"}
    assert second["values"]["listed_price"] is None and second["values"]["retail_price"] is None
    assert (
        quote(
            {
                "terms_price_status": "on_request",
                "terms_source_terms": second["raw"]["source_terms"],
            },
            "terms_",
        )["label"]
        == "Под заказ"
    )
    facts = {f["name"]: f["value"] for f in second["raw"]["param"]}
    assert (
        facts["Наличие манометра"],
        facts["Исполнение"],
        facts["Тип опоры"],
        facts["Монтажная площадка"],
    ) == ("да", "горизонтальное", "S", "есть")
    assert facts["Присоединительная резьба"] == "G 2-1/2″ M"
    assert "Номинальное давление" not in facts


@pytest.mark.parametrize(
    ("opts", "error"),
    [
        ({"duplicate": True}, "повтор артикула"),
        ({"dealer": "=42"}, "Формула"),
        ({"dealer": 0}, "положительная цена"),
    ],
)
def test_bad_row_cannot_publish_partial_prices(tmp_path, settings, opts, error):
    p = tmp_path / "Баки.xlsx"
    workbook(p, **opts)
    with pytest.raises(SourceFormatError, match=error):
        parse(settings, p)


def test_original_tank_workbook(settings):
    p = Path(os.getenv("PPC_TEST_KRATS_FILE", "examples/price_KRATS.xlsx"))
    if not p.is_file() and not os.getenv("PPC_TEST_KRATS_FILE"):
        pytest.skip("Исходный коммерческий прайс KRATS предоставляется отдельно")
    result = parse(settings, p)
    rows = {r["source_key"]: r for r in result.rows}
    assert result.price_date is None and len(rows) == len(result.rows) == 44
    assert sorted(Counter(r["raw"]["source_group"] for r in rows.values()).values()) == [20, 24]
    assert (
        result.counts["priced_rows"],
        result.counts["retail_prices"],
        result.counts["on_request"],
    ) == (33, 33, 11)
    for row in rows.values():
        v = row["values"]
        assert v["brand"] == "KRATS" and (v["currency"], v["vat_mode"], Decimal(v["vat_rate"])) == (
            "RUB",
            "unknown",
            22,
        )
        assert not any(
            v.get(k)
            for k in (
                "available_quantity",
                "wholesale_price",
                "manufacturer",
                "price_with_vat",
                "price_without_vat",
            )
        )
        assert all(dictionary().fact(**f)[1] is None for f in row["raw"]["param"])
    controls = {
        "VEMS-0008-00": ("1349.49", "1404.47", "1851.35"),
        "VEMS-0100-L0": ("7995.30", "8306.03", "10904.77"),
        "KR-EXP-0300V": ("19606.42", "24087.88", "30810.08"),
        "KR-EXP-2000V": ("310764.50", "352199.77", "466146.75"),
        "VHMS-0024-L0": ("2391.20", "2492.85", "3289.93"),
        "HHMS-0024-SP": ("2391.20", "2492.85", "3289.93"),
        "VHMS-0035-LO": ("2875.36", "3066.76", "4447.92"),
        "KR-HYD-1000VL": ("115420.96", "125808.84", "161274.85"),
    }
    for key, expected in controls.items():
        row = rows[key]
        v = row["values"]
        t = row["raw"]["source_terms"]
        amounts = (v["listed_price"], t["additional_prices"]["МОЦ"], v["retail_price"])
        assert [str(money(Decimal(x))) for x in amounts] == list(expected)
    assert (
        rows["VEMS-0008-00"]["raw"]["source_terms"]["original_prices"]["Дилер"]
        == "1349.4928333333332"
    )
    assert all(
        rows[key]["values"]["listed_price"] is None for key in ("KR-EXP-1500V", "KR-HYD-5000VL")
    )
