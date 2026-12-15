# tests/test_volgopromstroi.py
"""Независимый эталон всех цен двух страниц ФС-IX."""

from decimal import Decimal

from app.infrastructure.sources.volgopromstroi import VolgopromstroiParser
from tests.supplier_books import facts, original

REFERENCE = [
    [15, 6270, 6400, 7270, 7400, 8700, 9800],
    [20, 6840, 6980, 7840, 7980, 11950, 13050],
    [25, 7280, 7430, 8280, 8430, 14590, 15690],
    [32, 8890, 9080, 9890, 10080, 20850, 21950],
    [40, 10760, 10980, 11760, 11980, 23900, 25000],
    [50, 13080, 13350, 14080, 14350, 30520, 31620],
    [65, 15260, 15580, 16260, 16580, 38480, 39580],
    [80, 20990, 21420, 21990, 22420, 50430, 51530],
    [100, 25820, 26350, 26820, 27350, 64580, 65680],
    [125, 32920, 33600, 33920, 34600, 81950, 83050],
    [150, 38710, 39500, 39710, 40500, 107490, 108590],
    [200, 56540, 57700, 57540, 58700, 145450, 146550],
    [250, 75280, 76820, 76280, 77820, 229850, 230950],
    [300, 83800, 85530, 84800, 86530, 281730, 282830],
    [350, 133280, 136000, 134280, 137000, 407400, 408500],
]


def test_fs_ix_cells_and_body_materials(settings):
    doc = original(VolgopromstroiParser, settings, "Прайс на ФС-IX.pdf")
    assert doc.counts["pages"] == 2 and doc.counts["source_rows"] == 15
    assert doc.price_date is None and doc.counts["valid_until"] == "2026-12-31"
    assert len({r["source_key"] for r in doc.rows}) == len(doc.rows) == 90
    actual = {}
    for row in doc.rows:
        v = row["values"]
        assert v["currency"] == "RUB" and v["vat_mode"] == "excluded" and not v["vat_rate"]
        assert not v["mpn"] and not v.get("retail_price")
        f = facts(row)
        assert (
            f["Номинальное давление"] == "16"
            and f["Исходное обозначение ячейки сетки"] == "0,2(1,0)"
        )
        assert "12Х18Н10Т" in f["Материал сетки"]
        actual[
            int(f["Условный проход"]), f["Материал корпуса"].split()[-1], f["Магнитная вставка"]
        ] = Decimal(v["price_without_vat"])
    for dn, *amounts in REFERENCE:
        for i, steel in enumerate(("20", "09Г2С", "20", "09Г2С", "12Х18Н10Т", "12Х18Н10Т")):
            assert actual[dn, steel, "да" if i in (2, 3, 5) else "нет"] == amounts[i]
