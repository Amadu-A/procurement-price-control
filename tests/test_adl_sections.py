# tests/test_adl_sections.py
"""Полная фраза раздела и независимость фактов технического сопоставления."""

from datetime import date

import pytest

from app.domain.adl_offers import full_title, offer
from app.infrastructure.database.adl import source_record


@pytest.mark.parametrize(
    "title",
    [
        "Airfix R, PN 12, Tмакс. раб. = 70 °C, Расширительные баки Airfix R 25, PN10,",
        "Расширительные баки Airfix RP 200",
        "Airfix RP 200, расширительные БАКИ",
        "(расширительные\u00a0  \nбаки) Airfix R 25",
        "Расширительные баки/КИП",
    ],
)
def test_literal_title(title):
    assert full_title("Расширительные баки", title) == title


@pytest.mark.parametrize("section", [None, " ", " АдЛ", "Содержание", "Специальные\nпредложения"])
def test_service_section(section):
    assert full_title(section, " A/BC-5") == " A/BC-5"


@pytest.mark.parametrize(
    ("section", "item"),
    [
        ("Шаровые краны", "Шаровой кран Кран BV17.04.065.40."),
        ("КНС", "АБКНС КНС1 АА/2"),
        ("Арматура (в/в)", "Арматура (в/н) A"),
        ("Расширительные баки", "Нерасширительные баки Расширительные баки2"),
    ],
)
def test_full_words_only(section, item):
    result = full_title("  " + section + "\n", " " + item)
    assert result == section + " " + item
    assert full_title(section, result) == result


def test_promo_section_and_technical_fallback():
    promo = dict(
        name="Airfix R 25",
        pdf_section="Насосное оборудование",
        page=2,
        series="promo/sale",
        url="pdf",
        status="request",
        stamp="2026-12-01",
    )
    base = dict(
        name="Airfix R 25",
        display="Airfix R, PN10 Airfix R 25",
        sheet="Расширительные баки",
        url="xlsx",
        status="request",
        stamp="2026-12-01",
    )

    def make(row):
        return offer(
            dict(key="item", base=row, bases=[row] if row else [], promos=[promo]),
            1,
            None,
            date(2026, 12, 24),
        )

    pair = make(base)
    assert pair["values"]["name"] == "Расширительные баки " + base["display"]
    assert pair["raw"]["name"] == base["display"]
    single = make(None)
    assert single["values"]["name"] == "Насосное оборудование Airfix R 25"
    assert single["raw"]["name"] == "Airfix R 25"
    assert pair["values"]["model"] == single["values"]["model"] == "Airfix R 25"
    assert "pdf_section" not in source_record(promo)
    assert promo["pdf_section"] == "Насосное оборудование"
