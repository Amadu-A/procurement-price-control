# tests/test_ldrf_snapshot.py
"""Схема, защита от обрыва и сопоставление базы тарифа ЛД."""

import json
from decimal import Decimal

import pytest

from app.application.source_ports import SourceFormatError
from app.infrastructure.database.ldrf_snapshot import check_keys
from app.infrastructure.sources import ldrf
from tests.test_ldrf_publication import EAST, WEST, _row


def _parse(tmp_path, items):
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps({"products": items}, ensure_ascii=False, indent=2), encoding="utf-8")
    result = ldrf.parse_snapshot(path)
    try:
        return list(result.rows), result.counts
    finally:
        result.rows.close()


def test_repeat_sku_and_precise_terms(tmp_path, monkeypatch):
    monkeypatch.setattr(ldrf, "_CHUNK", 13)
    row = _row([WEST, EAST, WEST])
    row["productSku"] = "000 07.26 S"
    row["prices"][2]["price"] = "355.86000000000001"
    row["properties"] += [{"name": "Среда", "value": "Вода"}] * 2
    rows, counts = _parse(tmp_path, [row, row, dict(row, id=200)])
    assert counts["repeat_rows"] == 1 and counts["unique_items"] == 2
    assert counts["duplicate_skus"] == 1
    assert counts["warehouse_ids"] == [1, 2]
    for entry in rows:
        assert entry["raw"]["productSku"] == "000 07.26 S"
        assert entry["raw"]["ldrf_ambiguous_sku"]
        assert entry["raw"]["properties"] == row["properties"]
        terms = entry["raw"]["source_terms"]
        assert len(terms["warehouseStocks"]) == 2 and terms["selected"] == "personal"
        assert (
            next(t for t in terms["prices"] if t["priceType"] == "personal")["raw_price"]
            == "355.86000000000001"
        )
        assert Decimal(entry["values"]["listed_price"]) == Decimal("355.86")
    with pytest.raises(SourceFormatError, match="конфликт id"):
        _parse(tmp_path, [row, dict(row, name="Изменённый")])


@pytest.mark.parametrize(
    ("kind", "unit", "expected"),
    [
        ("Угольник", "шт", "шт"),
        ("Угольник", "м", None),
        ("Труба армированная", "м", "м"),
        ("Труба армированная", "шт", None),
        ("Комплект", "шт", None),
    ],
)
def test_verified_price_basis(tmp_path, kind, unit, expected):
    row = _row([WEST])
    row.update(
        name="Изделие LD FORS в бухте 50 м",
        properties=[
            dict(name="Единица измерения", value=unit),
            dict(name="Тип продукта", value=kind),
            dict(name="Кратность заказа", value="50"),
            dict(name="Торговая марка", value="LD"),
        ],
    )
    result = _parse(tmp_path, [row])[0][0]
    values = result["values"]
    assert values["price_unit"] == expected
    assert values["price_quantity"] == ("1" if expected else None)
    assert values["order_increment"] == "50" and values["vat_mode"] == "unknown"
    assert result["raw"]["source_terms"]["unconfirmed_price_unit"] is (expected is None)


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        [None],
        [WEST, dict(WEST, availableQuantity=9)],
        [dict(EAST, availableQuantity=-1)],
        [dict(EAST, availableQuantity=True)],
        [dict(EAST, warehouseName=" ")],
        [dict(EAST, warehouseId=0)],
        [dict(EAST, availableQuantity="0.000000001")],
    ],
)
def test_broken_stock(tmp_path, bad):
    with pytest.raises(SourceFormatError):
        _parse(tmp_path, [_row(bad)])


def test_precise_stock_and_price_loss(tmp_path):
    row = _row([dict(WEST, availableQuantity=0), dict(EAST, availableQuantity="0.01234567")])
    row["prices"][2]["price"] = 0
    row["prices"][0]["price"] = -1
    rows, counts = _parse(tmp_path, [row])
    terms = rows[0]["raw"]["source_terms"]
    assert terms["selected"] == "retail" and counts["nonpositive"] == 2
    assert terms["warehouseStocks"][-1]["availableQuantity"] == "0.01234567"
    row.update(price=None, prices=[])
    rows, counts = _parse(tmp_path, [row])
    assert rows[0]["values"]["listed_price"] is None
    assert counts["stock_rows"] == 1 and counts["priced_rows"] == 0
    row["prices"] = _row([])["prices"][:1]
    assert _parse(tmp_path, [row])[0][0]["raw"]["source_terms"]["selected"] == "moc"


@pytest.mark.parametrize("field", ldrf.FIELDS)
def test_missing_field(tmp_path, field):
    row = _row([])
    row.pop(field)
    with pytest.raises(SourceFormatError):
        _parse(tmp_path, [row])


@pytest.mark.parametrize(
    "change",
    [
        dict(price=0),
        dict(price=5),
        dict(properties=None),
        dict(id="1"),
        dict(productSku=15),
        dict(prices=None),
    ],
)
def test_contract(tmp_path, change):
    with pytest.raises(SourceFormatError):
        _parse(tmp_path, [dict(_row([]), **change)])


@pytest.mark.parametrize(
    "tail", ["", "]", "]} {}", ",]}", '],"next":1}', ',"foo"]}', '],"products":[]}']
)
def test_whole_document_required(tmp_path, tail):
    path = tmp_path / "broken.json"
    path.write_text('{"products":[' + json.dumps(_row([])) + tail)
    with pytest.raises(SourceFormatError):
        ldrf.parse_snapshot(path)
    with pytest.raises(SourceFormatError):
        _parse(tmp_path, [])


def test_id_remains_stable():
    old = {"1": "A1", "2": "A1"}
    check_keys(old, {"1": "A1"})
    check_keys(old, {"1": "A1", "2": "A1", "3": "B"})
    for new in ({"1": "B"}, {"3": "A1"}):
        with pytest.raises(SourceFormatError):
            check_keys(old, new)
