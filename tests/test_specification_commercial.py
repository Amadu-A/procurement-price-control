# tests/test_specification_commercial.py
"""Независимые примеры поставщиков, налога, коммерческой партии и сохранности экспорта."""

import json
from datetime import date
from decimal import Decimal as D

import pytest
from openpyxl import load_workbook
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import PatternFill

from app.domain.pricing import commercial_quantity
from app.domain.specification_prices import choose_price, specification_costs
from app.infrastructure.sources.generic import product_row
from app.infrastructure.specification_io import export, inspect_file, template
from app.presentation.schemas import PricingConfig
from app.presentation.specification_pricing_api import Options

DAY = date(2026, 12, 9)
CONTEXT = {"date": DAY, "comparison_currency": "RUB", "tax_comparison_mode": "estimate"}


def line(qty="1", unit="шт.", idx=0):
    return {"quantity": qty, "unit": unit, "row_id": idx}


def seller(name="А", **data):
    return {
        "supplier_name": name,
        "supplier_id": name,
        "offer_id": name,
        "offer_version_id": name + "v",
        "currency": "RUB",
        "price_unit": "шт.",
        "product_unit": "шт.",
        "price_quantity": D(1),
        "retail_price": D(1000),
        "vat_mode": "included",
        "discount_included": False,
        "created_at": date(2026, 1, 1),
        "price_date": DAY,
        **data,
    }


def rule(percent=10, **data):
    return {
        "id": "1",
        "enabled": True,
        "agreement_enabled": True,
        "discount_type": "percentage",
        "discount_value": D(percent),
        "whole_supplier": True,
        "scopes": [],
        "priority": 1,
        "stacking_mode": "exclusive",
        **data,
    }


def priced(row, *offers, rules=(), context=None, reasons=None):
    return choose_price(
        row, list(offers), {"А": list(rules)}, CONTEXT | (context or {}), reasons=reasons
    )


def coil(**overrides):
    return seller(
        **(
            {
                "price_unit": "бухта",
                "product_unit": "м",
                "pack_quantity": D(200),
                "retail_price": D(18000),
            }
            | overrides
        )
    )


@pytest.mark.parametrize(("qty", "expected", "excess"), [("657", "4", "143"), ("600", "3", "0")])
def test_coil_totals(qty, expected, excess):
    result = priced(line(qty, "п.м."), coil(), rules=[rule()])
    assert (result["supplier_unit"], result["supplier_quantity"], result["excess_quantity"]) == (
        "бухта (200 м)",
        expected,
        excess,
    )
    assert result["unit_changed"] and result["pack_size"] == "200"
    assert D(result["purchase_price"]) == 16200 and D(result["total"]) == D(expected) * 16200


def test_real_feed_packaging_never_uses_shipping_dimensions():
    params = [
        {"name": "Упаковка", "value": "бухта"},
        {"name": "Длина", "value": "200.000", "unit": "м"},
        {"name": "Длина упаковки", "value": "390", "unit": "мм"},
        {"name": "unit", "value": "шт"},
    ]
    o = seller(
        original_name="Кабель микрофонный, бухта 200м",
        price_unit="Штука",
        catalog_parameters=params,
        available_quantity=D(4),
        product_unit=None,
    )
    assert priced(line("657", "пог. м"), o)["actual_quantity"] == "800"
    reasons = []
    assert not priced(line("801", "м"), o, reasons=reasons) and "Остатка" in reasons[0]
    unknown = o | {"original_name": "Кабель", "catalog_parameters": params[:1] + params[2:]}
    assert (
        not priced(line("657", "м"), unknown, reasons=reasons) and "размер упаковки" in reasons[-1]
    )
    assert not priced(
        line("657", "м"), o | {"original_name": "Кабель, бухта 100 м"}, reasons=reasons
    )
    assert "несовместимые" in reasons[-1]
    assert not priced(
        line("657", "м"), o | {"original_name": "Кабель, бухта 200 м или 400 м"}, reasons=reasons
    )
    assert "альтернативные размеры" in reasons[-1]


def test_pack_basis_stock_and_minimum():
    box = seller(price_unit="упак.", pack_quantity=D(50), retail_price=D(2000))
    q = priced(line("135"), box)
    assert (q["supplier_unit"], q["supplier_quantity"], q["excess_quantity"], q["total"]) == (
        "упак. (50 шт.)",
        "3",
        "15",
        "6000.00",
    )
    assert priced(line("135"), box | {"price_quantity": D(50)})["total"] == "6000.00"
    each = seller(price_quantity=D(100), retail_price=D("0.33"))
    q = priced(line("300"), each)
    assert (q["supplier_quantity"], q["supplier_unit"], q["purchase_price"], q["total"]) == (
        "300",
        "шт.",
        "0.0033",
        "0.99",
    )
    q = priced(line("12"), seller(minimum_order_quantity=D(20), order_increment=D(6)))
    assert (q["actual_quantity"], q["excess_quantity"]) == ("24", "12")
    assert (
        priced(line("20", "пог. м"), seller(price_unit="м", product_unit="м"))["unit_changed"]
        is False
    )
    assert priced(line("135"), box | {"available_quantity": D(2)}) is None
    # Поштучная цена и обязательная упаковка не превращают цену одной штуки в цену коробки.
    q = priced(line("135"), seller(pack_quantity=D(50), retail_price=D(40)))
    assert (q["purchase_price"], q["total"]) == ("2000.00", "6000.00")


def test_retail_piece_in_transport_box():
    box = seller(
        pack_quantity=D(30),
        retail_price=D(322),
        price_with_vat=D(322),
        purchase_price_field="retail_price",
        source_terms={"retail_only": True},
    )
    for qty in ("1", "31"):
        result = priced(line(qty), box)
        assert result["purchase_price"] == "322.00"
        assert result["actual_quantity"] == qty and result["excess_quantity"] == "0"
        assert result["supplier_unit"] == "шт." and result["is_estimated"]
        assert D(result["total"]) == D(qty) * 322
        assert commercial_quantity(D(qty), box) == D(qty)
    limited = box | {"minimum_order_quantity": D(7), "order_increment": D(4)}
    assert priced(line(), limited)["actual_quantity"] == "8"
    required = box | {"source_terms": {"retail_only": True, "pack_informational": False}}
    assert priced(line(), required)["actual_quantity"] == "30"
    assert priced(line(), box | {"price_unit": "упак."})["actual_quantity"] == "30"


def test_total_ranking_and_equal_cost_prefer_less_overage():
    meter = seller("Б", price_unit="м", product_unit="м", retail_price=D(110))
    q = priced(line("657", "м"), coil(), meter, rules=[rule()])
    assert (q["supplier_id"], q["total"]) == ("А", "64800.00")
    meter["retail_price"] = D(100)
    assert priced(line("600", "м"), coil(retail_price=D(20000)), meter)["supplier_id"] == "Б"
    assert priced(line("1", "м"), coil(), meter)["supplier_id"] == "Б"


@pytest.mark.parametrize(
    ("changes", "p", "h", "estimated"),
    [
        ({}, 1000, "0", False),
        ({"discount_included": True}, 1000, "0", False),
        ({"discount_included": None}, 1000, "0", True),
    ],
)
def test_discount_status(changes, p, h, estimated):
    q = priced(line(), seller(**changes), rules=[] if not changes else [rule()])
    assert (D(q["purchase_price"]), q["discount_percent"], q["is_estimated"]) == (p, h, estimated)


def test_discount_scopes_and_amount_with_rounding():
    o = seller(
        product_id="valve",
        retail_price=D(1500),
        wholesale_price=D(700),
        purchase_price_field="retail_price",
    )
    valid = rule(
        15,
        whole_supplier=False,
        scopes=[{"product_id": "valve"}],
        min_quantity=D(20),
        min_amount=D(30000),
        amount_basis="goods_total",
    )
    assert priced(line("20"), o, rules=[valid])["total"] == "25500.00"
    assert priced(line("19"), o, rules=[valid])["discount_percent"] == "0"
    assert (
        priced(line("20"), o, rules=[valid | {"scopes": [{"product_id": "other"}]}])[
            "purchase_price"
        ]
        == "1500.00"
    )
    assert priced(line("20"), o, rules=[valid | {"project_code": "X"}])["discount_percent"] == "0"
    fixed = rule(
        100,
        discount_type="fixed_price",
        stacking_mode="stackable",
        agreement_date=date(2026, 12, 1),
    )
    q = priced(line("2"), o, rules=[fixed, rule(id="extra", stacking_mode="stackable")])
    assert (q["contract_price"], q["total"], q["discount_percent"], q["price_date"]) == (
        "100.00",
        "200.00",
        "0",
        "2026-12-01",
    )
    assert q["vat_basis"] == "unknown" and q["retail_vat_basis"] == "with_vat"


def test_contract_without_a_list_price_requires_applicable_dated_rule():
    assert "contract_guid" not in Options().model_dump(mode="json")
    contract_id = "a1746f09-fd01-4f26-a4ca-1dd373a0a565"
    assert (
        Options(contract_guid=contract_id).model_dump(mode="json")["contract_guid"] == contract_id
    )
    fixed = rule(300, discount_type="fixed_price", agreement_date=DAY, project_code="X")
    offer = seller(
        retail_price=None,
        price_status="on_request",
        vat_by_field={"contract_price": {"vat_mode": "included"}},
    )
    result = priced(line("3"), offer, rules=[fixed, rule()], context={"project_code": "X"})
    assert (
        result["contract_price"],
        result["retail_price"],
        result["discount_percent"],
        result["total"],
    ) == ("300.00", None, "0", "900.00")
    reasons = []
    assert (
        priced(line(), offer, rules=[fixed], reasons=reasons) is None
        and "неприменима" in reasons[0]
    )
    assert priced(line(), offer, rules=[fixed | {"agreement_date": None}]) is None
    q = priced(line(), seller(), rules=[rule(), rule(20, id="2")])
    assert q["is_estimated"] and q["discount_percent"] == "0" and "приоритет" in q["warnings"][0]


def test_multiple_rows_supplier_threshold_and_no_double_count():
    o = seller()
    matrix = {"p": [o], "n": [seller("Б", retail_price=D(10)), o]}
    rows = [line("1", idx=0), line("1", idx=1), line("1", idx=2)]
    matches = {"0": ["p"], "1": ["p"], "2": ["n"]}
    r = rule(min_amount=D(2000), amount_basis="supplier_total")
    prices = specification_costs(rows, matches, matrix, {"А": [r]}, CONTEXT)
    assert [p[0]["total"] for p in prices.values()] == ["900.00", "900.00", "10.00"]
    result = specification_costs(
        rows, matches, matrix, {"А": [r | {"min_amount": D(2500)}]}, CONTEXT
    )
    assert result["0"][0]["discount_percent"] == "0"


def test_tariff_specific_vat_and_comparable_ranking():
    o = seller(
        wholesale_price=D(500),
        purchase_price_field="wholesale_price",
        vat_mode="included",
        price_with_vat=D(500),
        vat_by_field={"retail_price": {"vat_mode": "excluded", "vat_rate": "20"}},
    )
    q = priced(line(), o, rules=[rule()])
    assert (q["retail_price"], q["purchase_price"], q["vat_basis"], q["vat_rate"]) == (
        "1200.00",
        "1080.00",
        "with_vat",
        "20",
    )
    unknown = o | {"vat_by_field": {}}
    assert priced(line(), unknown)["vat_basis"] == "unknown"
    for variant in (
        seller("Б", retail_price=D(2400)),
        seller("Б", retail_price=D(2400), vat_mode="no_vat"),
    ):
        assert priced(line(), unknown, variant)["supplier_id"] == "Б"
    q = priced(
        line(),
        seller(retail_price=None, price_without_vat=D(1000), vat_mode="excluded", vat_rate=D(20)),
    )
    assert (q["purchase_price"], q["retail_price"], q["vat_basis"]) == ("1200.00", None, "with_vat")
    q = priced(line(), seller(retail_price=None, price_without_vat=D(1000), vat_rate=None))
    assert q["total"] == "1000.00" and q["is_estimated"] and "Ставка НДС" in q["warnings"][0]


def test_openapi_requires_same_quote_and_preserves_observation_date():
    o = seller(
        source_adapter="vi_openapi",
        source_kind="openapi",
        sku="123",
        quote_sku="123",
        quote_region="R",
        region_id="R",
        quote_seen=date(2026, 11, 12),
        quote_currency_confirmed=True,
        observed_wholesale="700",
        observed_retail="1000",
        wholesale_price=D(700),
    )
    q = priced(line(), o, rules=[rule()], context={"quote_errors": {"А": "Таймаут"}})
    assert (q["contract_price"], q["discount_percent"], q["retail_price"], q["total"]) == (
        "700.00",
        "0",
        "1000.00",
        "700.00",
    )
    assert q["price_date"] == "2026-11-12" and q["is_estimated"] and q["quote_warning"]
    assert q["vat_basis"] == "unknown"
    assert priced(line(), o | {"observed_retail": "1100"})["retail_price"] is None
    assert priced(line(), o | {"observed_wholesale": "600"})["contract_price"] is None
    assert priced(line(), o | {"quote_region": "other"}) is None
    assert (
        priced(line(), seller(wholesale_price=D(100), retail_price=None))["contract_price"] is None
    )


def test_source_retains_field_tax_mapping():
    config = {
        "pricing": PricingConfig(
            purchase_price_field="wholesale_price",
            vat_by_field={"retail_price": {"vat_mode": "excluded", "vat_rate": "20"}},
        ).model_dump(mode="json")
    }
    row = product_row(
        {"name": "Кран", "unit": "шт.", "retail_price": "1000", "wholesale_price": "700"},
        config,
        "Лист",
        2,
        "wholesale_price",
    )
    assert row["pricing"]["vat_by_field"] == {
        "retail_price": {"vat_mode": "excluded", "vat_rate": "20"}
    }


def test_export_control_total_and_reprocessing(tmp_path):
    rows = [line("657", "м"), line("20"), line("135"), line("657", "м"), line("1")]
    offers = [
        coil(),
        seller(retail_price=D(1500)),
        seller(price_unit="упак.", pack_quantity=D(50), retail_price=D(2000)),
        coil(),
        seller(currency=None),
    ]
    rules = [[rule()], [rule(15)], [], [rule()], []]
    items = []
    for r, o, rr in zip(rows, offers, rules, strict=True):
        reasons = []
        value = priced(r, o, rules=rr, reasons=reasons) or {"reason": reasons[0]}
        items.append(
            {
                "source": {
                    "Caption": "Позиция",
                    "Units": r["unit"],
                    "Quantity": r["quantity"],
                    "Article": "0007",
                },
                "onec": {"code": "000001"},
                "matching": {"status": "approved"},
                "pricing": value,
            }
        )
    doc = {"file_name": "исходник", "items": items}
    original = tmp_path / "source.xlsx"
    w = template(doc)
    sheet = w.active
    sheet["C2"].fill = PatternFill("solid", fgColor="FFEEDDFF")
    sheet.conditional_formatting.add(
        "C2:C5", FormulaRule(formula=["1=1"], stopIfTrue=True, fill=PatternFill(bgColor="FFEEDDFF"))
    )
    w.save(original)
    w.close()
    out = tmp_path / "out.xlsx"
    final = tmp_path / "again.xlsx"
    indices = list(range(2, 7))
    export(original, doc, indices, out)
    export(out, json.loads(json.dumps(doc)), indices, final)
    wb = load_workbook(final)
    s = wb.active
    assert [s[c + "1"].value for c in ("Z", "AA", "AB", "AC", "AD", "AE")] == [
        "Наименование товара",
        "Артикул/MPN",
        "Источник цены",
        "Ссылка на карточку товара",
        "Ед. изм. поставщика",
        "Кол-во поставщика",
    ]
    assert s.max_column == 31 and sum(s[f"L{i}"].value for i in (2, 3, 4)) == 96300
    for i, item in enumerate(items[:4], 2):
        p = item["pricing"]
        assert (
            s[f"E{i}"].value == item["source"]["Quantity"]
            and s[f"N{i}"].value == "0007"
            and s[f"U{i}"].value == "000001"
        )
        assert s[f"AD{i}"].value == p["supplier_unit"]
        assert D(str(s[f"AE{i}"].value)) == D(p["supplier_quantity"])
        for col, key in (("I", "purchase_price"), ("K", "retail_price"), ("L", "total")):
            assert D(str(s[f"{col}{i}"].value)) == D(p[key])
        assert D(str(s[f"H{i}"].value)) * 100 == D(p["discount_percent"])
    assert s["H4"].number_format == "0%" and s["H6"].value is None
    assert s["AB6"].value is None and "Валюта" in s["I6"].comment.text
    assert (
        "800" in s["AE2"].comment.text
        and "143" in s["AE2"].comment.text
        and s["AE3"].comment is None
    )
    formats = [(g.sqref, r) for g in s.conditional_formatting for r in s.conditional_formatting[g]]
    assert len(formats) == 2
    (bounds, marker), (_, original_rule) = sorted(formats, key=lambda pair: pair[1].priority)
    assert "C2" in bounds and "AE2" in bounds and "C3" not in bounds and marker.priority == 1
    assert (
        original_rule.formula == ["1=1"]
        and original_rule.stopIfTrue
        and original_rule.priority == 2
    )
    assert marker.dxf.fill.fgColor.rgb == marker.dxf.fill.bgColor.rgb == "FFFFF2CC"
    assert s["C2"].fill.fgColor.rgb == "FFEEDDFF"
    wb.close()
    w = load_workbook(original)
    w.active["AB1"] = "Авторское поле"
    w.save(original)
    w.close()
    with pytest.raises(ValueError, match="AB"):
        inspect_file(original, original.name, 100, 5_000_000)


def test_preliminary_after_commercial_applicability_and_before_cost_comparison(tmp_path):
    tech = {
        "match_status": "preliminary",
        "unconfirmed_characteristics": [
            {"name": "Марка стали", "required_value": "Ст.35", "candidate_value": None}
        ],
        "technical_comment": "Перед закупкой подтвердить Ст.35.",
    }
    cheap = seller(
        "А", technical_match=tech, retail_price=D(10), vat_mode="unknown", discount_included=None
    )
    exact = seller("Б", retail_price=D(180))
    assert priced(line(), cheap, exact)["offer_id"] == "Б"
    weak = seller(
        "В",
        technical_match=tech
        | {"unconfirmed_characteristics": tech["unconfirmed_characteristics"] * 2},
        retail_price=D(1),
    )
    assert priced(line(), weak, cheap)["offer_id"] == "А"
    q = priced(line(), cheap, exact | {"price_unit": None})
    assert q["match_status"] == "preliminary" and q["is_estimated"]
    assert {"unknown_vat", "unknown_discount", "incomplete_product_match"} <= set(
        q["estimation_reasons"]
    )
    assert q["unpriced_exact_offers"][0]["offer_id"] == "Б"
    assert not priced(line(), cheap | {"price_unit": None})
    doc = {"items": [{"Caption": "Контроль", "Units": "м", "Quantity": 42}]}
    dest = tmp_path / "result.xlsx"
    q = priced(line("42", "м"), coil(retail_price=D(30), technical_match=tech))
    doc["items"][0]["pricing"] = q
    export(tmp_path / "source.json", doc, [2], dest)
    book = load_workbook(dest)
    sheet = book.active
    assert "Ст.35" in sheet["I2"].comment.text and "Излишек" in sheet["I2"].comment.text
    assert (
        "Излишек" in sheet["AE2"].comment.text
        and sheet["D2"].value == "м"
        and sheet["E2"].value == 42
    )
    rules = [
        (str(g.sqref), r)
        for g in sheet.conditional_formatting
        for r in sheet.conditional_formatting[g]
    ]
    assert next(r.priority for ref, r in rules if ref == "I2") == 1
    assert any("A2" in ref and r.priority > 1 for ref, r in rules)
    book.close()


@pytest.mark.parametrize(
    ("label", "size", "count", "excess"),
    [("бобина", 20, 3, 18), ("бухта", 50, 1, 8), ("рулон", 100, 1, 58)],
)
def test_confirmed_reel_sales_units(label, size, count, excess):
    o = seller(original_name=f"Металлорукав РЗ-ЦХ-16, {label} {size} м", price_unit="Штука")
    v = priced(line("42", "м"), o)
    assert (v["supplier_quantity"], v["actual_quantity"], v["excess_quantity"]) == (
        str(count),
        str(size * count),
        str(excess),
    )
    assert (
        priced(
            line("42", "м"),
            o | {"price_unit": "м", "order_increment": D(5), "minimum_order_quantity": D(50)},
        )["actual_quantity"]
        == "50"
    )


def test_sale_length_evidence_and_bare_numbers():
    for label in ("боб.", "бобины", "бухт.", "рул."):
        q = priced(line("22", "м"), seller(price_unit=f"{label} 10 м"))
        assert q["supplier_quantity"] == "3" and q["actual_quantity"] == "30"
    base = seller(
        original_name="Металлорукав РЗ-ЦХ-18 (100)",
        price_unit="шт.",
        catalog_parameters=[{"name": "Длина упаковки", "value": "100", "unit": "м"}],
    )
    assert not priced(line("42", "м"), base)
    assert (
        priced(line("42", "м"), base | {"original_name": "Металлорукав Р3-ЦХ-18 20м"})[
            "supplier_quantity"
        ]
        == "3"
    )
    assert (
        priced(
            line("42", "м"),
            base
            | {"catalog_parameters": [{"name": "Количество в бухте", "value": "100", "unit": "м"}]},
        )["actual_quantity"]
        == "100"
    )
    assert not priced(line("42", "м"), base | {"original_name": "Металлорукав 20 м или 50 м"})


def test_explicit_dealer_price_precedes_retail_without_implied_discount():
    offer = seller(
        purchase_price_field="purchase_price",
        listed_price=D("1349.49283333"),
        retail_price=D("1851.35"),
        vat_mode="unknown",
        vat_rate=D(22),
        discount_included=None,
    )
    result = priced(line("2"), offer)
    assert (result["price_type"], result["source_field"], result["total"]) == (
        "base",
        "listed_price",
        "2698.99",
    )
    assert result["discount_percent"] == "0" and result["is_estimated"]
    assert result["source_vat_mode"] == "unknown"
    assert priced(line(), offer, context={"tax_comparison_mode": "without_vat"}) is None
    assert priced(line(), {**offer, "listed_price": None}) is None
