# tests/test_adl_registration.py
"""Регистрация АДЛ, повторное подключение и сохранность прежних настроек в PostgreSQL."""

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, insert, select, update

from app.infrastructure.database.adl_registration import INN, register
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.schema import jobs, price_lists, sources, suppliers
from tests.test_fiztech_postgres import db as db

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"),
    reason="Нужна отдельная PostgreSQL procurement_quality с применёнными миграциями",
)


async def _only(conn, sid):
    return (
        (await conn.execute(select(sources).where(sources.c.supplier_id == sid))).mappings().one()
    )


async def _bootstrap(conn, source_id):
    return (
        (
            await conn.execute(
                select(jobs).where(jobs.c.source_id == source_id, jobs.c.actor == "bootstrap")
            )
        )
        .mappings()
        .one()
    )


async def test_initial_adl_registration_copies_schedule_once(db):
    c, conn = db
    source = await c.catalog.bootstrap("https://www.santech.ru/catalog/brandcatalogs/")
    await conn.execute(
        update(sources)
        .where(sources.c.id == source)
        .values(
            refresh_interval_hours=168,
            refresh_time="04:00",
            refresh_weekday=3,
            next_refresh_at=datetime.now(UTC) + timedelta(days=3),
        )
    )
    count = select(func.count()).select_from(suppliers)
    before = await conn.scalar(count)
    sid = await register(c.jobs, c.jobs.timezone)
    row = await _only(conn, sid)
    assert row["url"] == "https://adl.ru/price/" and row["enabled"] and row["full_catalog"]
    assert row["code"] == row["adapter"] == "adl" and row["kind"] == "xlsx"
    assert row["config"]["pricing"]["purchase_price_field"] == "retail_price"
    assert row["config"]["parser"] == "adl" and row["config"]["structured_only"]
    assert (
        row["config"]["allowed_hosts"]
        == row["config"]["robots_exempt_hosts"]
        == ["adl.ru", "www.adl.ru"]
    )
    assert row["config"]["respect_robots_txt"] is False
    assert row["refresh_interval_hours"] == 168 and row["refresh_weekday"] == 3
    assert row["refresh_time"] == "04:00" and row["next_refresh_at"] > datetime.now(UTC)
    job = await _bootstrap(conn, row["id"])
    assert job["kind"] == "refresh" and job["status"] == "queued"
    await conn.execute(
        update(sources)
        .where(sources.c.id == row["id"])
        .values(refresh_interval_hours=0, next_refresh_at=None, enabled=False)
    )
    assert await register(c.jobs, c.jobs.timezone) == sid
    assert await conn.scalar(count) == before + 1
    assert await conn.scalar(select(suppliers.c.inn).where(suppliers.c.id == sid)) == INN
    assert await conn.scalar(select(suppliers.c.kpp).where(suppliers.c.id == sid)) == "771801001"
    assert (await _bootstrap(conn, row["id"]))["id"] == job["id"]
    after = await _only(conn, sid)
    assert after["id"] == row["id"] and not after["enabled"]
    assert not after["refresh_interval_hours"] and after["next_refresh_at"] is None
    assert (
        await conn.scalar(select(sources.c.refresh_interval_hours).where(sources.c.id == source))
        == 168
    )


@pytest.mark.parametrize("manual", [True, False])
async def test_adl_existing_source_id_and_manual_history(db, manual):
    c, conn = db
    sid, ident, job_id, pl_id, binding = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    await conn.execute(
        insert(suppliers).values(
            id=sid, slug=f"other-{sid}", name="Местная карточка", inn=INN, onec_guid=binding
        )
    )
    await conn.execute(
        insert(sources).values(
            id=ident,
            supplier_id=sid,
            code="manual" if manual else "main",
            name="Прайс оператора" if manual else "Основной прайс",
            kind="xlsx",
            adapter="generic",
            enabled=False,
            full_catalog=False,
            config={"custom": "operator"} if manual else {},
        )
    )
    if manual:
        await conn.execute(
            insert(jobs).values(
                id=job_id, source_id=ident, status="succeeded", actor="operator", kind="upload"
            )
        )
        await conn.execute(
            insert(price_lists).values(
                id=pl_id,
                job_id=job_id,
                source_id=ident,
                sha256="0" * 64,
                filename="old.xlsx",
                size=128,
                origin="manual",
                received_at=datetime.now(UTC),
                is_current=True,
                parser_version="generic",
                summary={},
            )
        )
    assert await register(c.jobs, c.jobs.timezone) == sid
    row = await _only(conn, sid)
    assert row["id"] == ident and row["adapter"] == "adl" and row["enabled"]
    assert row["next_refresh_at"] > datetime.now(UTC)
    assert await conn.scalar(select(suppliers.c.onec_guid).where(suppliers.c.id == sid)) == binding
    assert (await _bootstrap(conn, ident))["kind"] == "refresh"
    if manual:
        assert row["config"]["custom"] == "operator"
        assert (
            await conn.scalar(select(price_lists.c.source_id).where(price_lists.c.id == pl_id))
            == ident
        )


@pytest.mark.parametrize("inn", [None, "7711111111"])
async def test_adl_name_cannot_override_contractor(db, inn):
    c, conn = db
    sid = uuid4()
    await conn.execute(
        insert(suppliers).values(
            id=sid, slug=f"other-{sid}", name="ООО «Торговый Дом АДЛ»", inn=inn
        )
    )
    with pytest.raises(Conflict, match="ИНН"):
        await register(c.jobs, c.jobs.timezone)
    assert await conn.scalar(select(suppliers.c.inn).where(suppliers.c.id == sid)) == inn
    assert not await conn.scalar(select(sources.c.id).where(sources.c.supplier_id == sid))


async def test_adl_source_with_other_inn_does_not_merge(db):
    c, conn = db
    sid = uuid4()
    await conn.execute(
        insert(suppliers).values(
            id=sid, slug=f"other-{sid}", name="Другой контрагент", inn="7711111111"
        )
    )
    await conn.execute(
        insert(sources).values(
            id=uuid4(),
            supplier_id=sid,
            code="adl",
            name="Прайс",
            kind="xlsx",
            adapter="generic",
            enabled=False,
            full_catalog=False,
        )
    )
    with pytest.raises(Conflict, match="ИНН"):
        await register(c.jobs, c.jobs.timezone)
    assert not await conn.scalar(select(suppliers.c.id).where(suppliers.c.inn == INN))
