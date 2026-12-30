# tests/test_ridan_registration.py
"""Заведение ООО «Ридан Трейд», проверка реестра и коммерческая проекция."""

import os
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import func, insert, select, update

from app.application.import_price import ImportPrice
from app.application.source_ports import SourceAccessError, SourceFormatError
from app.application.specification_refresh import channel
from app.application.supplier_connections import (
    ConnectionSettingsError,
    SourceChange,
    SupplierConnections,
    managed_ridan_page,
)
from app.domain import ridan
from app.domain.source_schedule import next_check
from app.infrastructure.database import ridan_registration as registration
from app.infrastructure.database.catalog import CurrentPrices, price_options, quote
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.schema import jobs, sources, suppliers
from app.infrastructure.sources.ridan.publication import Client

if os.getenv("PPC_TEST_POSTGRES_PORT"):
    from tests.test_fiztech_postgres import db as db

postgres = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна тестовая PostgreSQL"
)


@pytest.mark.parametrize("zone,clock", [("UTC", "03:00"), ("Europe/Moscow", "06:00")])
def test_one_weekly_schedule_and_safe_defaults(monkeypatch, zone, clock):
    sample = datetime(2026, 12, 30, 8, tzinfo=UTC)
    monkeypatch.setattr(registration, "now", lambda: sample)
    source = registration.source_values(uuid4(), uuid4(), zone)
    assert source["refresh_time"] == clock
    assert source["next_refresh_at"] == datetime(2027, 1, 2, 3, tzinfo=UTC)
    assert next_check(source, source["next_refresh_at"], zone) == datetime(
        2027, 1, 9, 3, tzinfo=UTC
    )
    assert source["refresh_weekday"] == 5 and source["refresh_interval_hours"] == 168
    assert source["full_catalog"] and source["url"] == ridan.BASE
    config = source["config"]
    assert config["parser"] == source["code"] == source["adapter"] == "ridan"
    assert config["structured_only"] and config["respect_robots_txt"]
    assert config["pricing"]["purchase_price_field"] == "listed_price"
    assert (
        channel(
            dict(
                source_adapter="ridan", can_refresh=True, source_id=source["id"], source_kind="xlsx"
            ),
            {},
        )
        is None
    )


@pytest.mark.parametrize(
    "url", [ridan.BASE, "https://www.ridan.ru/Price-Lists/?v=1", "https://ridan.ru/%70rice-lists"]
)
def test_never_use_generic_xlsx_for_registry(url, tmp_path):
    connections = SupplierConnections(None, None, None, tmp_path)
    assert managed_ridan_page(url)
    assert not managed_ridan_page("https://ridan.ru/contacts")
    with pytest.raises(ConnectionSettingsError, match="Ридан"):
        connections.settings(None, {"url": url, "enabled": True})


async def test_probe_counts_sections_and_links_without_price_download_or_job(
    monkeypatch, tmp_path, settings
):
    registry = [{"section_id": str(i % 4)} for i in range(17)]
    source = dict(registration.source_values(uuid4(), uuid4(), "UTC"), revision=6)
    repository = SimpleNamespace(
        get_source=AsyncMock(return_value=source), record_connection=AsyncMock()
    )
    client = Client(settings, tmp_path)
    index = Mock(return_value=registry)
    monkeypatch.setattr(client, "discover", index)
    downloader = Mock()
    connections = SupplierConnections(
        repository, downloader, None, tmp_path, ridan_probe=client.probe
    )
    changes = {"refresh_interval_hours": 0}
    assert await connections.prepare(source, changes, check=True) == SourceChange(
        changes, source["id"], 6
    )
    index.assert_not_called()
    for change in [{"url": None}, {"enabled": False}, {"auth_required": True}, {"config": {}}]:
        with pytest.raises(ConnectionSettingsError, match="расписание"):
            await connections.prepare(source, change)
    result = await connections.check(source["id"], {})
    assert (
        result.ok and result.http_status == 200 and result.filename == "Разделов 4 · публикаций 17"
    )
    repository.record_connection.assert_awaited_once()
    index.side_effect = SourceAccessError("Реестр недоступен", 403)
    failed = await connections.check(source["id"], {})
    assert not failed.ok and failed.http_status == 403
    downloader.download.assert_not_called()


async def test_import_only_managed_publications():
    client = AsyncMock()
    importer = ImportPrice(None, None, None, None, None, None, 6, None, None, ridan=client)
    source, job = {"adapter": "ridan"}, {"kind": "refresh", "parameters": {"ridan_revision": 1}}
    progress = AsyncMock()
    await importer.execute(job, source, progress)
    client.execute.assert_awaited_once_with(job, source, progress)
    with pytest.raises(SourceFormatError):
        await importer.execute(dict(job, kind="upload"), source, progress)
    with pytest.raises(SourceFormatError):
        await importer.execute(job, {"adapter": "generic"}, progress)


@pytest.mark.parametrize("prefix", ["", "terms_"])
async def test_price_date_is_specific_to_document_or_explicitly_missing(prefix):
    newest = dict(
        ridan=True,
        price_date="2026-12-28",
        original_currency="у.е.",
        unconfirmed_price_unit=True,
        warning="Скидка не подтверждена",
        price_labels={"price_with_vat": "РРЦ с НДС"},
    )
    row = dict(
        catalog_seen=datetime(2026, 12, 30, tzinfo=UTC),
        published_on=None,
        price_date=None,
        undated_price=True,
        adl_terms=newest,
    )
    for k, v in dict(
        price_with_vat=Decimal("122"),
        price_without_vat=Decimal("100"),
        listed_price=Decimal("122"),
        vat_mode="included",
        currency=None,
        price_unit="шт",
        price_quantity=1,
        source_terms={"ridan": True, "price_date": "2025-01-01"},
    ).items():
        row[prefix + k] = v
    display = CurrentPrices(None)
    latest = await display.current(row.copy(), prefix)
    shown = price_options(latest, prefix)
    assert len(shown) == 2 and shown[0]["label"] == "РРЦ с НДС"
    assert latest["price_date"] == shown[0]["date"] == date(2026, 12, 28)
    assert not latest["undated_price"] and latest["published_on"] == "2026-12-28"
    assert shown[0]["unconfirmed_price_unit"] and shown[0]["unit"] is None
    assert shown[0]["currency"] == "у.е." and latest[prefix + "currency"] is None
    assert shown[0]["amount"] == Decimal("122") and newest["warning"] in shown[0]["note"]
    blank = await display.current(dict(row, adl_terms=dict(newest, price_date=None)), prefix)
    assert blank["undated_price"] and not blank["price_date"] and not blank["published_on"]
    assert all(p["date"] is None for p in price_options(blank, prefix))
    assert (
        quote({prefix + "source_terms": newest, prefix + "price_status": "on_request"}, prefix)[
            "label"
        ]
        == "По запросу"
    )


@postgres
async def test_repeat_reuses_seller_and_disables_no_manual_settings(db):
    c, conn = db
    sid = uuid4()
    await conn.execute(
        insert(suppliers).values(
            id=uuid4(),
            slug="ridan-plant",
            inn="5017050538",
            name="ООО Ридан",
            website_url="https://ridan.ru/",
        )
    )
    await conn.execute(
        insert(suppliers).values(
            id=sid,
            slug="seller",
            inn=ridan.INN,
            kpp=ridan.KPP,
            name="Сохранённое имя",
            email="manual@example.org",
        )
    )
    result = await registration.register(c.jobs, "UTC")
    assert result["supplier_id"] == sid and result["job_id"]
    seller = (await conn.execute(select(suppliers).where(suppliers.c.id == sid))).mappings().one()
    assert seller["name"] == "Сохранённое имя" and seller["email"] == "manual@example.org"
    assert seller["legal_name"] == registration.DETAILS["legal_name"]
    source = (
        (await conn.execute(select(sources).where(sources.c.supplier_id == sid))).mappings().one()
    )
    job = (
        (await conn.execute(select(jobs).where(jobs.c.source_id == source["id"]))).mappings().one()
    )
    assert job["status"] == "queued" and job["parameters"]["ridan_revision"] == source["revision"]
    assert job["parameters"]["retry_revision"] == source["revision"]
    for field in ("inn", "kpp"):
        with pytest.raises(Conflict, match="Ридан"):
            await c.catalog.change_supplier({field: None}, "operator", sid)
    with pytest.raises(Conflict, match="Ридан"):
        await c.catalog.change_source(SourceChange({}, None, None), "operator", supplier_id=sid)
    with pytest.raises(Conflict, match="Ридан"):
        await c.catalog.change_source(
            SourceChange({"refresh_time": "01:00"}, source["id"], source["revision"]),
            "operator",
            supplier_id=sid,
        )
    await conn.execute(
        update(sources)
        .where(sources.c.id == source["id"])
        .values(refresh_interval_hours=0, next_refresh_at=None)
    )
    assert await registration.register(c.jobs, "UTC") == dict(result, job_id=None)
    records = await registration.status(c.jobs)
    assert len(records) == 1 and records[0]["next_refresh_at"] is None
    assert (
        await conn.scalar(
            select(func.count()).select_from(jobs).where(jobs.c.source_id == source["id"])
        )
        == 1
    )


@postgres
@pytest.mark.parametrize("conflict", ["kpp", "slug", "source"])
async def test_wrong_owner_never_registers_or_starts_import(db, conflict):
    c, conn = db
    sid = uuid4()
    await conn.execute(
        insert(suppliers).values(
            id=sid,
            name="Другая организация",
            slug="ridan" if conflict == "slug" else "other",
            inn=ridan.INN if conflict == "kpp" else "5017050538",
            kpp="500000000",
        )
    )
    if conflict == "source":
        await conn.execute(
            insert(sources).values(**registration.source_values(sid, uuid4(), "UTC"))
        )
    with pytest.raises(Conflict):
        await registration.register(c.jobs, "UTC")
    assert not await conn.scalar(
        select(suppliers.c.id).where(suppliers.c.inn == ridan.INN, suppliers.c.kpp == ridan.KPP)
    )
