# tests/test_cnp_prices.py
"""CNP — розничная оценка, выгрузка сохранённого результата и общий календарь серий."""

import os
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from openpyxl import load_workbook
from sqlalchemy import insert

from app.application.specification_refresh import channel
from app.application.supplier_connections import (
    ConnectionSettingsError,
    SourceChange,
    SupplierConnections,
)
from app.domain import cnp, currency
from app.domain.pricing import estimate
from app.domain.specification_onec import compact, enrich
from app.domain.specification_prices import choose_price
from app.domain.specification_recalculation import propose, recalculate
from app.domain.specification_review import initial, make_registry, merge_document
from app.infrastructure.database.catalog import Catalog, price_options, quote
from app.infrastructure.database.imports import price_record
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.schema import sources, suppliers
from app.infrastructure.specification_io import export
from app.presentation import catalog_api
from app.presentation.responses import SourceResult
from app.presentation.schemas import SourceSettings
from tests.test_fiztech_postgres import db as db
from tests.test_ldrf_prices import document
from tests.test_specification_commercial import CONTEXT, DAY, line, rule, seller


def _offer(*, confirmed=False, vat="included", status="numeric", rate=True):
    amount = "415" if status == "numeric" else None
    labels = dict.fromkeys(
        ("listed_price", "price_with_vat", "retail_price"), "Розничная цена · ориентир"
    )
    terms = dict(
        cnp=True,
        retail_only=True,
        unconfirmed_price_unit=not confirmed,
        price_labels=labels,
        vat_by_field={"retail_price": vat},
    )
    record = price_record(
        dict(
            listed_price=amount,
            retail_price=amount,
            unit="шт." if confirmed else None,
            currency="USD",
            vat_mode=vat,
            price_flags={"listed_price": status},
        ),
        "price_list",
    )
    item = seller(
        "CNP Russia",
        product_id="a",
        original_name="Насос CDM1-2FSWPC",
        source_adapter="cnp",
        can_refresh=True,
        source_id=cnp.RETAIL,
        source_kind="xlsx",
        supplier_article="CDM1-2FSWPC",
        source_terms=terms,
        purchase_price_field="retail_price",
        price_date=date(2026, 11, 1),
        **record,
    )
    rates = {"USD": dict(unit="90", effective=DAY.isoformat())} if rate else {}
    return currency.evaluate(item, DAY, dict(day=DAY.isoformat(), rates=rates))


@pytest.mark.parametrize("vat", ["included", "unknown"])
def test_one_quote_no_unit_no_order_saved_mapper_excel(tmp_path, vat):
    item = _offer(vat=vat)
    assert channel(item, CONTEXT) is None
    [price] = price_options(item)
    assert "ориентир" in price["label"] and "ЦБ" in price["label"]
    assert price["amount"] == Decimal(37350) and price["unconfirmed_price_unit"]
    assert not price["unit"] and not price["quantity"]
    assert estimate(Decimal(2), "шт.", item, CONTEXT, [])["goods_total"] is None
    assert Catalog.display_price({"id": "p"}, [item])["price_from"] is None
    doc = document(item)
    saved = merge_document(doc, make_registry(doc, [2]), initial())
    public = compact(enrich(saved))["items"][0]["pricing"]
    [candidate] = public["offers"]
    assert candidate["purchase_price"] is public["total"] is None
    assert candidate["raw_price"] == "37350.00" and candidate["raw_unit"] is None
    assert not candidate["order_allowed"] and candidate["requires_confirmation"]
    assert "единицу" in candidate["calculation_error"]
    assert candidate["valuation"]["currency"] == "USD"
    assert Decimal(candidate["valuation"]["original"]) == 415
    assert candidate["price_date"] == "2026-11-01"
    assert any("курс CNP" in s for s in candidate["warnings"])
    target = tmp_path / "result.xlsx"
    export(tmp_path / "input.json", saved, [2], target)
    book = load_workbook(target)
    try:
        assert book.active["I2"].value is None and book.active["L2"].value is None
        assert "единицу" in book.active["I2"].comment.text
    finally:
        book.close()


def test_confirmed_unit_only_reference_and_no_deduction():
    item = _offer(confirmed=True)
    assert choose_price(line(), [item], {}, CONTEXT) is None
    assert Catalog.display_price({"id": "p"}, [item])["price_from"] is None
    assert estimate(Decimal(2), "шт.", item, CONTEXT, [])["goods_total"] is None
    assert document(item, budget=False)["items"][0]["pricing"]["total"] is None
    result = document(item)["items"][0]["pricing"]
    assert result["total"] == "74700.00" and result["status"] == "reference"
    assert not result["order_allowed"] and result["discount_percent"] is None
    assert "ориентир" in result["source_description"]
    assert any("курс CNP" in message for message in result["warnings"])


def test_approval_rechecks_price_basis():
    item = _offer(confirmed=True)
    rows = make_registry(document(item), [2])
    state = initial()
    request = dict(action="select", row_id="0", offer_id=item["offer_id"])
    chosen, _ = propose(rows, state, request)
    recalculate(rows, state, chosen, request, {"a": [item]}, {}, CONTEXT)
    assert chosen["updates"]["0"]["price"]["total"] == "74700.00"
    approval = dict(action="approve")
    draft, _ = propose(rows, chosen, approval)
    _, changes = recalculate(rows, chosen, draft, approval, {"a": [_offer()]}, {}, CONTEXT)
    assert changes[0]["fields"]["total"] == ["74700.00", None]
    price = draft["updates"]["0"]["price"]
    assert price["requires_confirmation"] and not price["order_allowed"]


def test_no_rate_or_no_price_no_fallback_even_with_agreement():
    item = _offer(confirmed=True, rate=False)
    assert quote(item)["currency"] == "USD" and quote(item)["amount"] == 415
    assert document(item)["items"][0]["pricing"]["total"] is None
    fixed = rule(discount_type="fixed_price", agreement_date=DAY)
    for status in ("on_request", "missing"):
        item = _offer(status=status, confirmed=True)
        assert not price_options(item)
        assert not choose_price(line(), [item], {item["supplier_id"]: [fixed]}, CONTEXT)
        pricing = document(item)["items"][0]["pricing"]
        assert pricing["total"] is None
        reason = "Цена по запросу" if status == "on_request" else "отсутствует корректная"
        assert reason in pricing["variants"][0]["calculation_error"]


async def test_calendar_patch_only_for_master_preserves_config_without_http(tmp_path, settings):
    source = dict(
        id=uuid4(),
        supplier_id=uuid4(),
        code=cnp.RETAIL,
        revision=3,
        adapter="cnp",
        config={"parser": "cnp", "cnp_status": [{"key": cnp.SPARES}]},
        url=cnp.BASE,
    )
    catalog = SimpleNamespace(get_source=AsyncMock(return_value=source), change_source=AsyncMock())
    download = Mock()
    connections = SupplierConnections(catalog, download, None, tmp_path)
    container = SimpleNamespace(settings=settings, catalog=catalog, connections=connections)
    request = SimpleNamespace(
        session=dict(operator=True, csrf="test"),
        method="PATCH",
        headers={"X-CSRF-Token": "test"},
        app=SimpleNamespace(state=SimpleNamespace(container=container)),
    )
    body = SourceSettings(refresh_interval_hours=168, refresh_time="03:00", refresh_weekday=5)
    await catalog_api.patch_source(request, source["id"], body, True)
    change = catalog.change_source.await_args.args[0]
    assert change == SourceChange(body.settings(), source["id"], 3)
    for field in ({"url": None}, {"enabled": False}, {"auth_required": True}, {"config": {}}):
        with pytest.raises(ConnectionSettingsError, match="расписание"):
            await connections.prepare(source, field, check=True)
    with pytest.raises(ConnectionSettingsError, match="ЗИП"):
        await connections.prepare(dict(source, code=cnp.SPARES), body.settings())
    with pytest.raises(ConnectionSettingsError, match="CNP"):
        await connections.check(source["id"], {})
    with pytest.raises(ConnectionSettingsError, match="CNP"):
        await connections.check(None, {"url": cnp.BASE + "?page=1"})
    download.download.assert_not_called()


@pytest.mark.skipif(not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна тестовая PostgreSQL")
async def test_cnp_calendar_and_supplier_protection_in_database(db):
    c, conn = db
    sid, master, spares = uuid4(), uuid4(), uuid4()
    await conn.execute(
        insert(suppliers).values(id=sid, name="CNP", slug="cnp-test", inn=cnp.INN, kpp=cnp.KPP)
    )
    config = {"parser": "cnp", "cnp_status": [{"key": cnp.SPARES, "status": "accepted"}]}
    for ident, code in [(master, cnp.RETAIL), (spares, cnp.SPARES)]:
        await conn.execute(
            insert(sources).values(
                id=ident,
                supplier_id=sid,
                name=cnp.TITLES[code],
                code=code,
                adapter="cnp",
                kind="xlsx",
                config=config,
                url=cnp.BASE,
                enabled=True,
                full_catalog=True,
            )
        )
    for key in ("inn", "kpp"):
        with pytest.raises(Conflict, match="CNP"):
            await c.catalog.change_supplier({key: None}, "operator", sid)
    with pytest.raises(Conflict, match="CNP"):
        await c.catalog.change_source(SourceChange({}, None, None), "operator", supplier_id=sid)
    with pytest.raises(Conflict, match="ЗИП"):
        await c.catalog.change_source(SourceChange({}, spares, 1), "operator", supplier_id=sid)
    schedule = dict(refresh_interval_hours=168, refresh_time="03:00", refresh_weekday=5)
    change = await c.connections.prepare(await c.catalog.get_source(master), schedule, check=True)
    result = await c.catalog.change_source(change, "operator", supplier_id=sid)
    public = SourceResult.model_validate(result)
    assert public.config == config and public.adapter == "cnp" and public.next_refresh_at
    assert public.refresh_time == "03:00" and public.refresh_weekday == 5
    await c.jobs.enqueue(master, "operator")
    with pytest.raises(Conflict, match="обновления"):
        change = await c.connections.prepare(
            await c.catalog.get_source(master), {"refresh_interval_hours": 0}
        )
        await c.catalog.change_source(change, "operator", supplier_id=sid)
