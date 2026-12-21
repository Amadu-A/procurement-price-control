# tests/test_audit_blocks.py
"""Отбор блоков пропущенных совпадений независимо от доказательства идентичности."""

import json

import pytest

from app.infrastructure.database.matching_audit.blocks import candidates


def _row(i, name="", *, card=None, mpn=None, seller="a", article=None):
    return {
        "id": str(i),
        "product_id": str(i if card is None else card),
        "supplier_id": seller,
        "mpn_raw": mpn,
        "supplier_article": article,
        "original_name": name,
        "source_item_key": "одинаковый ключ не является MPN",
    }


def test_distinct_blocks_and_coverage():
    rows = [
        _row(1, "Клапан XR-004", mpn="XR-004", article="AA01"),
        _row(2, "Клапан XR-004", mpn="XR-004", article="AA01"),
        _row(3, "Клапан другой формы", seller="b", article="xr‐004"),
        _row(4, "Блок для водоснабжения (XR‑004)", seller="b"),
        _row(5, "Кран", card=6, mpn="AZ025"),
        _row(6, "Кран", mpn="AZ025"),
        _row(7),
    ]
    stats = {}
    result = list(candidates(iter(rows), stats))
    assert result == [
        ("mpn_raw+normalized+supplier_article+title", ["1", "2"]),
        ("normalized", ["1", "2", "3"]),
        ("designation", ["1", "2", "3", "4"]),
    ]
    assert list(candidates(reversed(rows), {})) == result
    assert stats["groups"] == stats["same_supplier_groups"] + stats["cross_supplier_groups"] == 3
    assert stats["candidate_offers"] == stats["candidate_products"] == 4
    assert stats["no_key"] == 1
    assert stats["scanned_offers"] == stats["no_candidate"] + stats["candidate_offers"] == 7
    assert stats["by_kind"]["mpn_raw"]["one_card"] == 1
    json.dumps(stats)


@pytest.mark.parametrize(
    "designation",
    ["X-0002", "X-002B", "X-002/A", "X-002.6", "YX-002", "X-002*", "X002"],
)
def test_code_boundaries(designation):
    rows = [_row(1, "Насос", mpn="X-002"), _row(2, f"Насос {designation}", mpn=designation)]
    assert not list(candidates(rows, {}))


def test_title_multiword_article_and_unknown_model():
    rows = [
        _row(1, "Насос", mpn="AQS 082-S"),
        _row(2, "Насос AQS 082-S"),
        _row(3, "Насос AQS 082-SX"),
        _row(4, "Корпус МН-771"),
        _row(5, "Блок электронный мн-771"),
        _row(6, "Датчик", article="003-012/7"),
        _row(7, "Датчик 003-012/7"),
        _row(8, "Датчик 003-012/77"),
    ]
    assert list(candidates(rows, {})) == [
        ("designation", ["1", "2"]),
        ("designation", ["4", "5"]),
        ("designation", ["6", "7"]),
    ]


def test_matching_on_unmerged_technical_fields_without_mpn():
    rows = [
        _row(1, "Клапан фланцевый Ду20 Ру16"),
        _row(2, "Клапан DN 20 PN 16"),
        _row(3, "Клапан DN 16 PN 20"),
        _row(4, "Щит 60х40 см"),
        _row(5, "Щит металлический 600 × 400 мм"),
        _row(6, "Щит 400×600 мм"),
        _row(7, "Щит ≥600×400 мм"),
        _row(8, "Датчик модель ЮРА DN25"),
        _row(9, "Датчик погружной серия Юра Ду 25"),
    ]
    assert list(candidates(rows, {})) == [
        ("type_parameters", ["1", "2"]),
        ("type_parameters", ["4", "5"]),
        ("type_model_parameters", ["8", "9"]),
    ]


def test_frequent_group_does_not_hide_rarer_key_or_produce_all_pairs():
    rows = [
        _row(i, f"Группа YK-567 вариант {i}", article="AA-003", mpn="001" if i < 2 else None)
        for i in range(100)
    ]
    stats = {}
    assert list(candidates(rows, stats)) == [("mpn_raw+normalized", ["0", "1"])]
    assert stats["by_kind"]["designation"]["frequent_keys"] == 1
    assert stats["by_kind"]["supplier_article"]["frequent_keys"] == 1
    assert stats["frequent_offers"] == 100
    assert stats["skipped_frequent_without_candidate"] == 98
