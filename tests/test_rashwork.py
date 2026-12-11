# tests/test_rashwork.py
"""Контрольные книги ручных профилей РАШВОРК без исходных коммерческих документов."""

from datetime import date
from io import BytesIO

import pytest
from openpyxl import Workbook

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.rashwork import CATALOG, COMPARISON, RashworkParser
from app.infrastructure.sources.rashwork_facts import technical


def sample(main, *, rate=13, retail=100, formula=None, tag="200-050-16"):
    book = Workbook()
    s = book.active
    s.title = "Лист_1" if main else "Лист1"
    name = f"Затвор дисковый поворотный РАШВОРК {tag}, DN050, PN16, М/Ф, рукоятка"
    if main:
        s["B1"], s["B2"] = "Прайс контрольного получателя", "Цены на 18.08.2026"
        header = [
            "Код",
            "Артикул",
            "Наименование",
            "Розница без НДС (CNY)",
            "Розница с НДС (CNY)",
            "Скидка",
            "Итого цена БЕЗ НДС (CNY)",
            "Итого цена с НДС (CNY)",
            None,
            "Курс Руб/CNY",
            rate,
        ]
        for j, v in enumerate(header, 1):
            s.cell(4, j, v)
        for i, label, level in ((5, "Затворы", 0), (6, "Исполнение Ф/Ф", 1)):
            s.merge_cells(start_row=i, end_row=i, start_column=2, end_column=3)
            s.cell(i, 2, label)
            s.row_dimensions[i].outlineLevel = level
            s.cell(i, 14, f"=J{i}/1.22")
        for j, v in enumerate(
            [
                "00000241",
                tag,
                name,
                100,
                122,
                35,
                65,
                79.3,
                None,
                formula or "=H7*$K$4",
                None,
                rate,
                "=(E7*L7)/1.22",
                "=J7/1.22",
            ],
            1,
        ):
            s.cell(7, j, v)
    else:
        s.append(
            [
                None,
                None,
                "Артикул",
                "Наименование",
                "Диаметр",
                "Номинальное давление, МПа",
                "Температурный диапазон",
                "Розница без НДС",
                "Скидка",
                "Цена со скидкой",
            ]
        )
        s.append(
            [
                None,
                None,
                tag,
                name,
                50,
                1.6,
                "-15…+110°C",
                retail,
                0.2755,
                formula or "=H2-(H2*I2)",
                "=SUM(1,1)",
            ]
        )
    result = BytesIO()
    book.save(result)
    return result.getvalue()


@pytest.mark.parametrize("main", [False, True])
def test_verified_formulas_and_document_terms(tmp_path, settings, main):
    path = tmp_path / "пример.xlsx"
    path.write_bytes(sample(main))
    cfg = {"parser": CATALOG if main else COMPARISON}
    read = RashworkParser(settings)
    parsed = read.parse_configured(path, cfg, lambda *_: None)
    row = parsed.rows[0]
    assert parsed.price_date == (date(2026, 8, 18) if main else None)
    assert row["source_key"] == ("00000241" if main else "РАШВОРК:200-050-16")
    assert row["values"]["discount_included"] is True
    if main:
        assert row["values"]["price_with_vat"] == "1030.90"
        assert row["values"]["price_without_vat"] == "845.00"
        assert row["values"]["category_path"] == ["Затворы", "Исполнение Ф/Ф"]
        assert row["raw"]["source_terms"]["rub_per_cny"] == "13"
    else:
        assert row["values"]["listed_price"] == "72.45"
        assert "K" not in row["raw"]["source_cells"]
    path.write_bytes(sample(main, formula="=SUM(1,2)"))
    with pytest.raises(SourceFormatError, match="формула"):
        read.parse_configured(path, cfg, lambda *_: None)


def test_pressure_conflict_and_seal_temperature():
    params, issues, _ = technical(
        "Кран пробковый PN25, уплотнение - EPDM",
        [],
        None,
        None,
        15,
        1.6,
        "EPDM: -15…+95°C\nVITON: -15…+130°C",
    )
    assert {p["value"] for p in params if p["name"] == "Номинальное давление"} == {"25", "16"}
    assert [p["value"] for p in params if p["name"] == "Температурный диапазон"] == ["-15…+95"]
    assert issues[0]["field"] == "Номинальное давление"
