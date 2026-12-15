# tests/test_xotpipe.py
"""Ценовые колонки, независимые исполнения и коммерческие варианты XOTPIPE."""

from collections import Counter
from decimal import Decimal
from uuid import uuid4

from app.infrastructure.database.imports import price_record
from app.infrastructure.database.product_identity import make_plan
from app.infrastructure.sources.xotpipe import XotpipeParser
from tests.supplier_books import facts, original


def test_commercial_pair_uses_existing_identity_guard():
    source = {"id": uuid4(), "supplier_id": uuid4(), "config": {"parser": "xotpipe_xls"}}

    def entry(key, sig):
        return (
            (source["id"], key),
            dict(name="Цилиндр XOTPIPE 20×100", brand="XOTPIPE", configuration_key=sig),
            {},
        )

    plan = make_plan(
        {},
        {},
        [
            entry("целиком", "xotpipe:A"),
            entry("посегментно", "xotpipe:A"),
            entry("другое", "xotpipe:B"),
        ],
        source,
        {},
        {},
        set(),
        set(),
        [],
    )
    assert len(plan.targets) == 3 and len(plan.cards) == 2


def test_xotpipe_matrix(settings):
    doc = original(XotpipeParser, settings, "Хотпайп_price.xls")
    assert str(doc.price_date) == "2024-11-11"
    c = doc.counts
    assert (c["numeric"], c["on_request"], c["dashes"], c["restrictions"]) == (
        44340,
        34278,
        7923,
        9156,
    )
    assert c["unique_items"] == 76528 and c["repeat_rows"] == 2090
    assert len({(r["sheet"], r["row"]) for r in doc.rows}) == 78618
    assert len({r["values"]["configuration_key"] for r in doc.rows}) == 72542
    totals = Counter()
    for r in doc.rows:
        v = r["values"]
        assert not v["mpn"] and v["vat_rate"] is None and v["currency"] == "RUB"
        assert "Условный проход" not in facts(r)
        if v["price_with_vat"] is None:
            assert price_record(v, "price_list")["price_status"] == "on_request"
        else:
            totals[r["sheet"]] += 1
    assert list(totals.values()) == [11368, 13615, 6991, 6682, 5684]
    assert {r["raw"]["source_terms"]["manufacturing_group"] for r in doc.rows} == {
        "A",
        "B",
        "C",
        None,
    }
    cells = {
        (r["sheet"], r["raw"]["price_cell"]): r
        for r in doc.rows
        if r["raw"]["physical_row"] in (9, 39)
    }
    for sheet, pairs in zip(
        totals,
        (
            {"E9": 156, "G9": 180, "L9": 195, "Q9": 233, "AA9": 33},
            {"F39": 584, "I39": 591},
            {"F9": 314},
            {"F9": 372},
            {"E9": 794},
        ),
        strict=True,
    ):
        for cell, price in pairs.items():
            assert Decimal(cells[sheet, cell]["values"]["price_with_vat"]) == price
    a, b = (cells["Кашированные", col] for col in ("F39", "I39"))
    assert (
        a["source_key"] != b["source_key"]
        and a["values"]["configuration_key"] == b["values"]["configuration_key"]
    )
    assert [r["raw"]["source_terms"]["delivery_mode"] for r in (a, b)] == ["посегментно", "целиком"]
    assert facts(cells["Без покрытия", "L9"])["Угол отвода"] == "90"
    assert facts(cells["Кашированные НГ", "F9"])["Серия"].endswith("Alu1")
    assert facts(cells["С покрытием Outside", "F9"])["Длина"] == "1"
    assert cells["С покрытием Outside", "F9"]["values"]["price_unit"] == "м"
    assert cells["Без покрытия", "L9"]["values"]["price_unit"] == "шт."
    assert facts(cells["В окожушке", "E9"])["Тип покрытия"] == "Оцинкованная оболочка"
