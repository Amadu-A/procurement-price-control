# tests/test_adl_catalog.py
"""Проверки текущего курса АДЛ, повторных публикаций и неизменяемой истории."""

from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.application.supplier_connections import SourceChange
from app.domain.specification_prices import price_offer
from app.infrastructure.database import currencies as adl_rates
from app.infrastructure.database.catalog import AdlPrices, Catalog
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.specification import SpecificationCatalog
from tests.test_adl_pricing import _BASE, _CONTEXT, _DAY, _OFFER, _RATE, _ROW, _TERMS


def _result(*rows):
    result = MagicMock()
    result.mappings.return_value = rows
    return result


def _record(prefix=""):
    terms = dict(_TERMS, retail_only=True, promos=[], price_date="2026-12-03")
    observation = dict(terms, base=dict(_BASE, stamp="2026-12-07T10:00:00"))
    return dict(
        adl_terms=observation,
        supplier_article="A",
        source_kind="xlsx",
        product_url=None,
        product_id=uuid4(),
        quote_region=None,
        is_available_in_source=True,
        current_source=True,
        published_on="2026-12-03",
        **{
            prefix + "source_terms": terms,
            prefix + "retail_price": Decimal("99"),
            prefix + "price_without_vat": Decimal("99"),
            prefix + "currency": "RUB",
            prefix + "price_status": "numeric",
        },
    )


@pytest.mark.parametrize("rate,amount", [(_RATE, Decimal("17325.00")), (None, None)])
async def test_catalog_page_and_card_read_one_rate_and_latest_observation(
    monkeypatch, rate, amount
):
    monkeypatch.setattr(adl_rates, "today", lambda: _DAY)
    conn = AsyncMock()
    reader = AsyncMock(return_value=rate)
    monkeypatch.setattr(adl_rates, "rate_for", reader)
    conn.execute.return_value = _result(_record("terms_"))
    prices = AdlPrices(conn)
    foreign = dict(source_terms={"retail_only": True}, retail_price=Decimal("70"))
    assert await prices.current(dict(foreign, adl_terms=None)) == foreign
    reader.assert_not_awaited()
    listing = await prices.current(_record())
    [card] = await Catalog._offers(conn, uuid4(), prices)
    reader.assert_awaited_once()
    assert listing["price_without_vat"] == card["terms_price_without_vat"] == amount
    assert (
        listing["retail_price"] == card["terms_retail_price"] == card["quote"]["amount"] == amount
    )
    assert listing["price_date"] == card["price_date"] == date(2026, 12, 7)
    assert card["terms_source_terms"]["rate"] == rate
    assert card["published_on"] == "2026-12-07" and "adl_terms" not in card
    if rate:
        assert len(card["prices"]) == 1 and card["quote"]["date"] == card["price_date"]
    else:
        assert not card["prices"] and "165 у. е." in card["quote"]["label"]


async def test_catalog_history_keeps_original_rubles_and_publication(monkeypatch):
    reader = Catalog(MagicMock(), 1, 1, "UTC")
    read_rate = AsyncMock()
    monkeypatch.setattr(adl_rates, "rate_for", read_rate)
    row = _record()
    row.pop("adl_terms")
    row["price_date"] = date(2026, 12, 18)
    reader.rows = AsyncMock(return_value=[row])
    [past] = await reader.history(uuid4())
    read_rate.assert_not_awaited()
    assert past["quote"]["date"] == past["price_date"] == date(2026, 12, 3)
    assert past["quote"]["amount"] == past["retail_price"] == Decimal("99")


async def test_commercial_uses_one_rate_per_document_across_sql_batches(monkeypatch):
    monkeypatch.setattr(adl_rates, "today", lambda: _DAY)
    catalog = SpecificationCatalog(None, None)
    conn = AsyncMock()
    reader = AsyncMock(return_value={**_RATE, "eur": "120"})
    monkeypatch.setattr(adl_rates, "rate_for", reader)
    table = [{**_OFFER, **_record()} for _ in range(2)]
    conn.execute.side_effect = [_result(row) for row in table]
    grouped, _ = await catalog.commercial([uuid4() for _ in range(513)], connection=conn, rules={})
    reader.assert_awaited_once()
    assert conn.execute.await_count == 2
    assert "adl_terms" in str(conn.execute.await_args.args[0].compile(dialect=postgresql.dialect()))
    for row in table:
        [offer] = grouped[str(row["product_id"])]
        result = price_offer(_ROW, offer, [], _CONTEXT)
        assert offer["retail_price"] == Decimal("20790.00")
        assert result["purchase_price"] == "20790.00" and result["price_date"] == "2026-12-07"


async def test_managed_adl_source_rejects_duplicate_and_change_of_legal_entity():
    engine = MagicMock()
    reader = Catalog(engine, 1, 1, "UTC")
    conn = engine.begin.return_value.__aenter__.return_value
    conn.scalar = AsyncMock(return_value="adl")
    conn.execute = AsyncMock(return_value=MagicMock())
    supplier = uuid4()
    with pytest.raises(Conflict, match="один существующий источник"):
        await reader.write_source(conn, supplier, None, SourceChange({}, None, None), "test")
    conn.execute.assert_not_awaited()
    conn.execute.return_value.mappings.return_value.one_or_none.return_value = {"inn": None}
    with pytest.raises(Conflict, match="ИНН"):
        await reader.change_supplier({"inn": None}, "test", supplier)
