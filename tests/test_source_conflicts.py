# tests/test_source_conflicts.py
"""Порог остановки, подтверждённая редакция кода и независимые признаки исполнения."""

from app.domain.product_identity import Evidence, differences
from app.domain.source_conflicts import limit_exceeded, same_item


def test_thresholds():
    assert not limit_exceeded(2, 200, 2, 1)
    assert limit_exceeded(3, 200, 100, 1)
    assert limit_exceeded(3, 1000, 2, 1)
    assert limit_exceeded(1, 1, 1, 1)
    assert not limit_exceeded(1, 4, 50, 1)
    assert limit_exceeded(1, 10, 0, 1)


def test_all_differences():
    left = Evidence.from_values(
        {"article": "09-E", "unit": "шт.", "brand": "Ring", "model": "X-1", "execution": "П"}
    )
    right = Evidence.from_values({"article": "9-E", "unit": "м", "model": "X-1А", "execution": "Л"})
    assert set(differences(left, right)) == {"article", "unit", "model", "execution"}
    assert not differences(left, Evidence.from_values({"unit": "шт", "brand": " RING  "}))


def test_extra_code_requires_verifiable_technical_equivalence():
    raw = dict(barcode="08923", offer_id="42", param=[{"name": "Размер", "value": "16"}])
    old = dict(brand="Store", name="Диск 16 Store AB-007", raw=raw)
    row = {
        "raw": raw.copy(),
        "values": dict(name="Диск 16 AB-007 Store ТП-1002003004", brand="Store"),
    }
    change = {"model": ["ab-007", "тп-1002003004"]}
    assert same_item(old, row, change)
    for k in raw:
        assert not same_item(old, dict(row, raw={**raw, k: None}), change)
    row["values"]["name"] = "Диск 16 AB-007-A Store ТП-1002003004"
    assert not same_item(old, row, change)
    assert not same_item(old, row, {"model": ["ab-007", "ab-007-a"]})


def test_series_not_suffix():
    old = dict(
        name="Кран SX030 бренд 030-07",
        brand="Бренд",
        jde_number="A-03",
        unit="шт",
        raw={"info": "page"},
    )
    row = {"raw": old["raw"], "values": {**old, "name": "Кран SX030 бренд SX-030-07"}}
    diff = {"article": ["030-07", "sx-030-07"]}
    assert same_item(old, row, diff)
    assert not same_item(old, row, {"article": ["030-07", "sx-30-07"]})
    assert not same_item(old, row, {**diff, "unit": ["м", "шт"]})
    assert not same_item(old, {**row, "raw": {"info": "other"}}, diff)
