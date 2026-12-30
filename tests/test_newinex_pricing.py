# tests/test_newinex_pricing.py
"""Основной тариф NEWINEX от XLSX до плана закупки, спецификации и 1С."""

import json
from decimal import Decimal

import pytest
from openpyxl import load_workbook

from app.domain.pricing import estimate
from app.domain.specification_article_matching import _compare
from app.domain.specification_inputs import prepare
from app.domain.specification_onec import compact, enrich
from app.domain.specification_prices import choose_price
from app.domain.specification_profiles import assess_profile, profile
from app.domain.specification_selection import name_input
from app.infrastructure.database.imports import price_record
from app.infrastructure.sources.newinex import NewinexParser
from app.infrastructure.specification_io import export
from tests.newinex_books import dump, workbook
from tests.test_ldrf_prices import document
from tests.test_specification_commercial import CONTEXT, line, seller


@pytest.fixture
def offers(settings, tmp_path):
    book = workbook()
    book["УПП SRM-B-XX"]["E6"] = None
    src = tmp_path / "price_19112026.xlsx"
    src.write_bytes(dump(book))
    config = dict(original_filename=src.name, commercial={"currency": "RUB"})
    doc = NewinexParser(settings).parse_configured(src, config, lambda *_: None)
    return {
        r["values"]["article"]: seller(
            "NEWINEX",
            product_id="a",
            original_name=r["values"]["name"],
            supplier_article=r["values"]["article"],
            source_terms=r["raw"]["source_terms"],
            purchase_price_field="listed_price",
            price_date=doc.price_date,
            undated_price=True,
            **price_record(r["values"], "price_list"),
        )
        for r in doc.rows
    }


def test_price_for_two_never_uses_oem(offers, tmp_path):
    item = offers["SRM-B-0,75"]
    assert item["source_terms"]["oem_price"] == "9257.25"
    price = choose_price(line("2"), [item], {}, CONTEXT)
    assert price["source_field"] == "listed_price"
    assert price["discount_percent"] == "0" and not price["discount_rule_ids"]
    assert price["total"] == "24686.00" and price["price_date"] is None
    plan = estimate(Decimal(2), "шт.", item, CONTEXT, [])
    assert plan["goods_total"] == Decimal(24686) and not plan["discount_amount"]
    doc = dict(
        items=[dict(Caption=item["original_name"], Quantity=2, Units="шт.", pricing=price)],
        pricing_summary=dict(currency="RUB"),
    )
    onec = compact(enrich(doc))
    selected = onec["items"][0]["pricing"]
    assert selected["purchase_price"] == selected["source_unit_price"] == "12343.00"
    assert "9257" not in json.dumps(onec)
    target = tmp_path / "result.xlsx"
    export(tmp_path / "mapper.json", doc, [2], target)
    book = load_workbook(target)
    try:
        assert [c.value for c in book.active["F2:L2"][0]] == [
            None,
            "RUB",
            0,
            12343,
            None,
            None,
            24686,
        ]
    finally:
        book.close()


def test_retail_mirror_cannot_become_a_purchase_price(offers):
    item = offers["DST-1.5-KS-IP65"]
    assert item["listed_price"] == item["retail_price"] == Decimal("24107.59")
    assert choose_price(line("2"), [item], {}, CONTEXT) is None
    plan = estimate(Decimal(2), "шт.", item, CONTEXT, [])
    assert plan["goods_total"] is None and plan["commercial_price_type"] == "retail_price"
    assert plan["source_price"] == item["retail_price"]
    assert document(item, budget=False)["items"][0]["pricing"]["total"] is None
    doc = compact(enrich(document(item)))
    price = doc["items"][0]["pricing"]
    assert price["total"] == "48215.18" and price["status"] == "reference"
    assert price["source_field"] == "retail_price" and price["discount_percent"] is None
    assert not price["order_allowed"] and "РРЦ" in price["source_description"]
    assert "18080" not in json.dumps(doc)
    assert document(dict(item, retail_price=None))["items"][0]["pricing"]["total"] is None


def test_missing_base_price_cannot_be_substituted(offers):
    item = offers["SRM-B-18,5"]
    assert item["source_terms"]["oem_price"] and item["listed_price"] is None
    assert choose_price(line("2"), [item], {}, CONTEXT) is None
    assert estimate(Decimal(2), "шт.", item, CONTEXT, [])["goods_total"] is None
    assert document(item)["items"][0]["pricing"]["total"] is None


def test_drive_requires_own_complete_model_and_matching_voltage():
    code = "DST-1.5-KS-IP65"
    offer = dict(
        name=f"Преобразователи частоты DST-KS-IP65 {code}, 3 фазы 380 В",
        mpn=code,
        article=code,
        brand="NEWINEX",
        sheet_profile="newinex_xlsx",
    )
    own = [
        dict(name="Тип изделия", value="Преобразователь частоты"),
        dict(name="Модель", value=code),
        dict(name="Степень защиты", value="IP65"),
        dict(name="Входное напряжение", value="380", unit="В"),
    ]

    def check(requested=code, suffix="", facts=own):
        row = dict(
            name=f"Преобразователь частоты NEWINEX {requested}{suffix}",
            article=requested,
            brand="NEWINEX",
        )
        return _compare(
            row,
            dict(profile=profile(row)),
            offer,
            offer,
            [],
            facts,
            set(),
            set(),
            requested.lower(),
        )

    assert check()["match_status"] == "exact"
    assert check(suffix=" 380 В")["accepted"]
    assert check(suffix=" 220 В")["conflicting_characteristics"]
    assert check("DST-1.5-KS")["conflicting_characteristics"]
    assert check(facts=own[2:])["conflicting_characteristics"]

    # Второй проход убирает артикул из поисковой фразы. Это не опровергает
    # его совпадение, но несовместимое напряжение всё равно блокирует модель.
    for suffix, valid in (("", True), (" 220 В", False)):
        row = dict(
            name=f"Преобразователь частоты NEWINEX {code}{suffix}",
            article=code,
            brand="NEWINEX",
            unit="шт.",
            note="",
        )
        search, features = name_input(row, prepare(row, []))
        assert not search["article"] and code not in search["name"]
        second = assess_profile(search, features["profile"], offer, own)
        assert second["accepted"] is valid
        assert bool(second["conflicting_characteristics"]) is not valid
