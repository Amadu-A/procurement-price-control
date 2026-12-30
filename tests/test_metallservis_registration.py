# tests/test_metallservis_registration.py
"""Заведение АО «МЕТАЛЛСЕРВИС», проверка реестра и коммерческая проекция."""

import os
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import func, insert, select, update

from app.application.source_ports import SourceConnectionResult
from app.application.specification_refresh import channel
from app.application.supplier_connections import (
    ConnectionSettingsError,
    SourceChange,
    SupplierConnections,
    managed_metallservis_page,
)
from app.domain import metallservis
from app.domain.source_schedule import next_check
from app.infrastructure.database import metallservis_registration as registration
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.schema import jobs, sources, suppliers

if os.getenv("PPC_TEST_POSTGRES_PORT"):
    from tests.test_fiztech_postgres import db as db

postgres = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна тестовая PostgreSQL"
)


@pytest.mark.parametrize("zone,clock", [("UTC", "04:00"), ("Europe/Moscow", "07:00")])
def test_one_weekly_schedule_and_safe_defaults(monkeypatch, zone, clock):
    sample = datetime(2026, 12, 30, 8, tzinfo=UTC)
    monkeypatch.setattr(registration, "now", lambda: sample)
    source = registration.source_values(uuid4(), uuid4(), zone)
    assert source["refresh_time"] == clock
    assert source["next_refresh_at"] == datetime(2027, 1, 2, 4, tzinfo=UTC)
    assert next_check(source, source["next_refresh_at"], zone) == datetime(
        2027, 1, 9, 4, tzinfo=UTC
    )
    assert source["refresh_weekday"] == 5 and source["refresh_interval_hours"] == 168
    assert source["full_catalog"] and source["url"] == metallservis.BASE
    config = source["config"]
    assert config["parser"] == source["code"] == source["adapter"] == "metallservis"
    assert config["structured_only"] and config["respect_robots_txt"]
    assert config["pricing"]["purchase_price_field"] == "listed_price"
    assert (
        channel(
            dict(
                source_adapter="metallservis",
                can_refresh=True,
                source_id=source["id"],
                source_kind="xlsx",
            ),
            {},
        )
        is None
    )


@pytest.mark.parametrize(
    "url",
    [
        metallservis.BASE,
        "https://www.mc.ru/Price/MSK/?v=1",
        "https://mc.ru/%70rices/metserv.zip?v=2",
    ],
)
def test_never_use_generic_xlsx_for_registry(url, tmp_path):

    connections = SupplierConnections(None, None, None, tmp_path)
    assert managed_metallservis_page(url)
    assert not managed_metallservis_page("https://mc.ru/price/spb")
    with pytest.raises(ConnectionSettingsError, match="МЕТАЛЛСЕРВИС"):
        connections.settings(None, {"url": url, "enabled": True})


async def test_probe_only_page(tmp_path):
    source = dict(registration.source_values(uuid4(), uuid4(), "UTC"), revision=6)
    repository = SimpleNamespace(
        get_source=AsyncMock(return_value=source), record_connection=AsyncMock()
    )
    index = AsyncMock(
        return_value=SourceConnectionResult(True, 200, filename="Москва · metserv.zip")
    )
    downloader = Mock()
    connections = SupplierConnections(
        repository, downloader, None, tmp_path, metallservis_probe=index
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
    assert result.ok and result.http_status == 200 and result.filename == "Москва · metserv.zip"
    index.assert_awaited_once()
    repository.record_connection.assert_awaited_once()
    downloader.download.assert_not_called()


@postgres
async def test_repeat_reuses_seller_and_disables_no_manual_settings(db):
    c, conn = db
    sid = uuid4()
    await conn.execute(
        insert(suppliers).values(
            id=uuid4(),
            slug="metallservis-plant",
            inn="7721562305",
            name="ООО МЕТАЛЛСЕРВИС",
            website_url="https://mc.ru/",
        )
    )
    await conn.execute(
        insert(suppliers).values(
            id=sid,
            slug="seller",
            inn=metallservis.INN,
            kpp=metallservis.KPP,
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
    assert job["status"] == "queued"
    assert source["refresh_time"] == "04:00"
    for field in ("inn", "kpp"):
        with pytest.raises(Conflict, match="МЕТАЛЛСЕРВИС"):
            await c.catalog.change_supplier({field: None}, "operator", sid)
    with pytest.raises(Conflict, match="МЕТАЛЛСЕРВИС"):
        await c.catalog.change_source(SourceChange({}, None, None), "operator", supplier_id=sid)
    with pytest.raises(Conflict, match="МЕТАЛЛСЕРВИС"):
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
            slug="metallservis" if conflict == "slug" else "other",
            inn=metallservis.INN if conflict == "kpp" else "7721562305",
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
        select(suppliers.c.id).where(
            suppliers.c.inn == metallservis.INN, suppliers.c.kpp == metallservis.KPP
        )
    )
