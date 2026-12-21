# tests/test_adl_matching.py
"""Сверка исполнений АДЛ, включая повторные публикации двух кампаний."""

import json
from collections import Counter
from decimal import Decimal
from pathlib import Path

import pytest

from app.domain.adl_matching import candidate_index, candidates, reconcile

_ORIGINALS = Path("examples/ADL_Codex")
_BASE = {
    "name": "AG-01",
    "sku": "AB01C00044",
    "unit": "шт",
    "stamp": "2026-03-04T15:00:00",
    "series": "primary",
    "line_id": "sheet!B2",
    "attributes": {"DN": "10", "PN": "25"},
    "net": "100",
    "currency": "RUB",
    "status": "priced",
}
_PROMO = {
    "name": "AG-01 Ду010 Ру25",
    "code": "00044",
    "unit": "шт",
    "stamp": "2026-04-04",
    "series": "spring",
    "line_id": "page1:25",
    "status": "candidate",
    "quantity": "10",
    "net": "95",
}


def test_only_adl_numbers_and_no_weaker_match_after_full_sku():
    index = candidate_index([_BASE, {"sku": "NO-123-45600044"}, {"sku": "11200044-X"}])
    assert candidates(_PROMO, index) == [_BASE]
    assert not candidates({"code": "44"}, index)
    assert not candidates({"code": "123"}, index)
    assert not candidates({"sku": "XX01C00044", "code": "00044"}, index)
    assert candidates({"sku": "ab01c00044"}, index) == [_BASE]
    explicit = {**_BASE, "sku": "BB00Q12345", "code": "00 044"}
    assert candidates(_PROMO, candidate_index([explicit, _BASE])) == [explicit]
    assert candidates({"code": "79 351"}, candidate_index([{"sku": "79351"}])) == [{"sku": "79351"}]


def test_two_books_keep_sources_and_stable_key_on_republication():
    later = {
        **_BASE,
        "series": "additional",
        "stamp": "2026-03-04T15:00:01",
        "net": None,
        "status": "request",
    }
    promo2 = {**_PROMO, "series": "second", "stamp": "2026-04-05"}
    products, issues = reconcile([_BASE, later], [_PROMO, promo2])
    assert not issues and len(products) == 1
    product = products[0]
    assert product["base"] == later
    assert product["bases"] == [later, _BASE]
    assert product["promos"] == [promo2, _PROMO]
    original, _ = reconcile([_BASE], [])
    assert original[0]["key"] == product["key"]
    assert reconcile([later, _BASE], [promo2, _PROMO]) == (products, issues)
    assert not reconcile([_BASE, later], [])[0][0]["promos"]


def test_same_stamp_different_base_prices_go_to_review():
    products, issues = reconcile([_BASE, {**_BASE, "net": "101"}], [])
    assert products[0]["base"]["net"] is None
    assert issues[0]["candidates"] == [products[0]["key"]]
    assert "Расхождение" in issues[0]["reason"]


@pytest.mark.parametrize(
    "override",
    [
        {"name": "AG-01B"},
        {"name": "AG-01-2"},
        {"name": "AG-01 Ду15"},
        {"unit": "м"},
        {"unit": None},
        {"name": "AG-01 PN16"},
        {"sku": "AA00A00044"},
        {"status": "review"},
    ],
)
def test_numeric_suffix_alone_cannot_replace_the_price(override):
    products, issues = reconcile([_BASE], [{**_PROMO, **override}])
    assert len(products) == 1 and not products[0]["promos"]
    assert issues and issues[0]["reason"]


def test_distinct_dn_and_manual_binding_confirm_unit():
    other = {**_BASE, "attributes": {"DN": "15", "PN": "25"}}
    products, issues = reconcile([_BASE, other], [_PROMO])
    assert not issues and len(products) == 2
    selected = next(p for p in products if p["promos"])
    assert selected["base"] == _BASE
    without_unit = {**_PROMO, "unit": None, "name": "AG-01"}
    assert reconcile([_BASE, other], [without_unit])[1]
    approved = {**without_unit, "manual_key": selected["key"]}
    items, issues = reconcile([other, _BASE], [approved])
    assert not issues
    assert [r["unit"] for p in items for r in p["promos"]] == ["шт"]
    assert reconcile([other], [approved])[1]


def test_technical_contradiction_and_competing_executions():
    base = {**_BASE, "name": "VR-B", "attributes": {"Тмакс., °С": "110", "PN": "16"}}
    promo = {**_PROMO, "name": "VR-B Тмах=110"}
    assert reconcile([base], [promo])[0][0]["promos"] == [promo]
    assert "Тмакс" in reconcile([base], [{**promo, "name": "VR-B Тмах=120"}])[1][0]["reason"]
    variant = {**base, "attributes": {"Тмакс., °С": "110", "PN": "25"}}
    items, issues = reconcile([base, variant], [promo])
    assert all(not i["promos"] for i in items)
    assert issues[0]["reason"] == "Несколько исполнений"


def test_without_code_link_model_alone_does_not_confirm_the_pump():
    base = {**_BASE, "name": "Насос PT 12-10", "attributes": {"Ном. мощность": "2,0 кВт"}}
    promo = {
        **_PROMO,
        "code": "445566",
        "kind": "pump",
        "name": "Насос PT 12-10 2 кВт",
        "flow": "32",
        "head": "12",
    }
    rows, issues = reconcile([base], [promo])
    assert len(rows) == 1 and not rows[0]["promos"] and "параметры" in issues[0]["reason"]
    confirmed = {**base, "attributes": {"Мощность": "2", "Макс. расход": "32", "Макс. напор": "12"}}
    assert reconcile([confirmed], [promo])[0][0]["promos"] == [promo]


def test_no_sku_requires_name_parameters_and_unit():
    x, y = [
        {**_BASE, "sku": "", "attributes": {"Наружный диаметр": v, "DN": 10}} for v in ("14", "16")
    ]
    items, issues = reconcile([x, y], [_PROMO])
    assert len(items) == 2 and len(issues[0]["candidates"]) == 2
    result, issues = reconcile([{**_BASE, "sku": ""}], [_PROMO])
    assert not issues and result[0]["promos"] == [_PROMO]
    assert reconcile([{**_BASE, "sku": "", "attributes": {}}], [_PROMO])[1]


def test_independent_limited_promotion_without_catalog_entry():
    lot = {**_PROMO, "name": "Устройство DA-07 2 кВт, 4 А", "kind": "lot", "sku": "EC07M00044"}
    products, issues = reconcile([], [lot, {**lot, "series": "autumn"}])
    assert not issues and len(products) == 1 and products[0]["base"] is None
    assert len(products[0]["promos"]) == 2
    assert not reconcile([], [{**lot, "quantity": None}])[0]
    assert not reconcile([], [lot, {**lot, "name": "Устройство DA-08 3 кВт, 4 А"}])[0]


def test_mixed_case_technical_attributes_and_missing_optional_data():
    rows = [
        {**_BASE, "name": "Насос MHC 100-80-160", "attributes": {"Мощность, кВт": kw}}
        for kw in ("11", "15", "18.5")
    ]
    promo = {**_PROMO, "kind": "pump", "name": "Насос МНС 100-80-160/18,5 18,5 кВт 3х380 В"}
    products, issues = reconcile(rows, [promo])
    assert not issues and len(products) == 3
    assert next(p for p in products if p["promos"])["base"] == rows[2]
    assert reconcile(rows, [{**promo, "name": "Насос MHC 100-80-160"}])[1]
    complementary = [
        {**_BASE, "attributes": dict(_BASE["attributes"], **d)}
        for d in ({"Материал": "сталь"}, {"Присоединение": "с/с"})
    ]
    assert len(reconcile(complementary, [])[0]) == 1
    cast = {**_BASE, "attributes": dict(_BASE["attributes"], Материал="чугун")}
    assert len(reconcile([complementary[0], cast], [])[0]) == 2


@pytest.mark.skipif(
    not (_ORIGINALS / "manifest.json").is_file(), reason="Нужны контрольные прайсы АДЛ"
)
def test_checked_adl_campaigns_and_real_matrix():
    from app.infrastructure.sources.adl.parser import parse

    manifest = json.loads((_ORIGINALS / "manifest.json").read_text("utf-8"))
    bases, promos = [], []
    for series, publication in manifest.items():
        path = _ORIGINALS / "adl" / publication["filename"]
        for n, row in enumerate(parse(path)):
            if not row.get("skip"):
                target = bases if "sheet" in row else promos
                target.append(
                    {**row, "series": series, "line_id": str(n), "stamp": publication["stamp"]}
                )
    index = candidate_index(bases)
    candidate_counts = {r["code"]: len(candidates(r, index)) for r in promos if r["code"]}
    assert Counter(candidate_counts.values()) == {0: 339, 1: 126, 2: 10}
    products, issues = reconcile(bases, promos)
    assert len(products) == len({p["key"] for p in products})
    assert sum(len(p["bases"]) for p in products) == len(bases)
    assert sum(len(p["promos"]) for p in products) + len(issues) == len(promos) == 590

    def by_sku(sku):
        return [p for p in products if p["base"] and p["base"]["sku"] == sku]

    (pump,) = by_sku("NE02A396966")
    assert pump["base"]["status"] == "request"
    assert [(p["stamp"], p["net"], p["quantity"]) for p in pump["promos"]] == [
        ("2026-11-03", Decimal("5408.01"), 1),
        ("2026-10-14", Decimal("5408.01"), 1),
    ]
    assert len(by_sku("BL09A661565")) == len(by_sku("BN01A79351")) == 2
    assert any("PN" in p["reason"] for p in issues if p["code"] == "79351")
    assert any("Расход" in p["reason"] for p in issues if p["code"] == "625128")
    (lot,) = (r for p in products for r in p["promos"] if r["sku"] == "EH02A632399")
    assert lot["net"] == Decimal("6814.96") and lot["quantity"] == 5
