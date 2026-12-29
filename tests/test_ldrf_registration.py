# tests/test_ldrf_registration.py
"""Подключение ЛД в изолированной PostgreSQL, календарь и повторные действия оператора."""

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, insert, select, update

from app.domain.ldrf import URL
from app.domain.source_schedule import MOSCOW_TIMEZONE, next_check, schedule_timezone
from app.infrastructure.database import jobs as job_store
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.ldrf_registration import CODE, INN, KPP, register, status
from app.infrastructure.database.schema import jobs, sources, suppliers
from tests.test_fiztech_postgres import db as db

postgres = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"),
    reason="Нужна отдельная PostgreSQL procurement_quality с применёнными миграциями",
)
SLOT = datetime(2027, 1, 2, tzinfo=UTC)
WEEK = timedelta(weeks=1)


@pytest.mark.parametrize(
    ("zone", "clock", "time"),
    [(MOSCOW_TIMEZONE, MOSCOW_TIMEZONE, "03:00"), ("America/New_York", "UTC", "00:00")],
)
def test_saturday_slot(zone, clock, time):
    source = dict(adapter="ldrf", refresh_weekday=5, refresh_interval_hours=168, refresh_time=time)
    assert schedule_timezone(source, zone) == clock
    source["config"] = {"schedule_timezone": clock}
    for now in (datetime(2026, 12, 28, tzinfo=UTC), SLOT - timedelta(seconds=1)):
        assert next_check(source, now, zone) == SLOT
    assert next_check(source, SLOT, zone) == SLOT + WEEK
    assert next_check(source, SLOT, "Europe/Vilnius") == SLOT + WEEK
    summer = SLOT + 26 * WEEK
    assert next_check(source, summer, zone) == summer + WEEK
    source["refresh_interval_hours"] = 0
    assert next_check(source, SLOT, zone) is None


@postgres
async def test_register_once_and_keep_pride_separate(db):
    c, conn = db
    other, old = uuid4(), uuid4()
    await conn.execute(
        insert(suppliers).values(
            id=other,
            slug="pride",
            name="ООО «ЛД ПРАЙД»",
            inn="7449114775",
            kpp=KPP,
            website_url="https://лд.рф/",
        )
    )
    await conn.execute(
        insert(sources).values(
            id=old,
            supplier_id=other,
            name="ЛД ПРАЙД",
            code="ld_pride_brass_fittings",
            adapter="generic",
            kind="xlsx",
            enabled=False,
            full_catalog=False,
        )
    )
    assert (await status(c.jobs))["status"] == "not_registered"
    first = await register(c.jobs, MOSCOW_TIMEZONE)
    sid, ident = first["supplier_id"], first["source_id"]
    assert first["status"] == "queued" and first["job_id"] and first["price_list_id"] is None
    assert await register(c.jobs, "UTC") == first == await status(c.jobs)
    assert (
        await conn.scalar(select(func.count()).select_from(jobs).where(jobs.c.source_id == ident))
        == 1
    )
    assert (
        await conn.scalar(select(sources.c.supplier_id).where(sources.c.id == old)) == other != sid
    )
    supplier = (await conn.execute(select(suppliers).where(suppliers.c.id == sid))).mappings().one()
    assert (supplier["inn"], supplier["kpp"], supplier["slug"]) == (INN, KPP, "ldrf")
    assert supplier["email"] == "office@chsgs.ru" and supplier["website_url"] == "https://лд.рф/"
    assert not supplier["onec_guid"] and not supplier["contact_name"]
    (source,) = await c.catalog.source_list(sid)
    assert source["url"] == URL and source["code"] == CODE and source["adapter"] == "ldrf"
    assert source["full_catalog"] and source["enabled"] and source["connection_ok"] is None
    assert source["refresh_interval_hours"] == 168 and source["refresh_weekday"] == 5
    assert source["refresh_time"] == "03:00" and source["next_refresh_at"].weekday() == 5
    assert source["next_refresh_at"].hour == 0
    assert await c.jobs.enqueue(ident, "operator") == first["job_id"]
    with pytest.raises(Conflict, match="КПП"):
        await c.catalog.change_supplier({"kpp": "123456789"}, "operator", sid)
    with pytest.raises(Conflict, match="обновления"):
        change = await c.connections.prepare(source, {"refresh_interval_hours": 0})
        await c.catalog.change_source(change, "operator", supplier_id=sid)


@postgres
async def test_placeholder_contacts_and_disabled_calendar_survive_repeated_registration(db):
    c, conn = db
    sid, ident, binding = uuid4(), uuid4(), uuid4()
    await conn.execute(
        insert(suppliers).values(
            id=sid,
            slug="local",
            name="Местная карточка",
            inn=INN,
            kpp=KPP,
            onec_guid=binding,
            notes="Для снабжения",
            phone="123",
            contact_name="Иван",
        )
    )
    await conn.execute(
        insert(sources).values(
            id=ident,
            supplier_id=sid,
            name="Основной прайс",
            code="main",
            adapter="generic",
            kind="xlsx",
            enabled=False,
            full_catalog=False,
        )
    )
    result = await register(c.jobs, "Europe/Vilnius", start=False)
    assert (
        result["job_id"] is None and result["supplier_id"] == sid and result["source_id"] == ident
    )
    assert result["timezone"] == "UTC" and result["refresh_time"] == "00:00"
    owner = (await conn.execute(select(suppliers).where(suppliers.c.id == sid))).mappings().one()
    assert owner["onec_guid"] == binding and owner["slug"] == "local"
    assert owner["contact_name"] == "Иван" and owner["phone"] == "123"
    assert owner["notes"] == "Для снабжения"
    source = await c.catalog.get_source(ident)
    change = await c.connections.prepare(source, {"refresh_interval_hours": 0}, check=True)
    await c.catalog.change_source(change, "operator", supplier_id=sid)
    repeated = await register(c.jobs, MOSCOW_TIMEZONE)
    assert repeated["next_refresh_at"] is None and repeated["refresh_interval_hours"] == 0
    assert repeated["enabled"] and repeated["job_id"] is None
    job = await c.jobs.enqueue(ident, "operator")
    assert job and (await status(c.jobs))["job_id"] == job
    history = await c.catalog.job_list(source_id=ident)
    assert [row["id"] for row in history] == [job]
    assert await c.catalog.job_list(source_id=uuid4()) == []


@postgres
@pytest.mark.parametrize("kind", ["archive", "other_inn", "other_kpp", "draft", "source"])
async def test_conflicting_owner_cannot_be_reassigned(db, kind):
    c, conn = db
    sid = uuid4()
    await conn.execute(
        insert(suppliers).values(
            id=sid,
            name="ООО «ТД „ЛД“»" if kind != "source" else "Другой",
            slug="other",
            inn=None
            if kind == "draft"
            else "7700000001"
            if kind in {"other_inn", "source"}
            else INN,
            kpp="770000001" if kind == "other_kpp" else KPP,
            archived_at=datetime.now(UTC) if kind == "archive" else None,
        )
    )
    if kind == "source":
        await conn.execute(
            insert(sources).values(
                id=uuid4(),
                supplier_id=sid,
                name="Чужой",
                code=CODE,
                adapter="generic",
                kind="xlsx",
                enabled=False,
                full_catalog=False,
            )
        )
    with pytest.raises(Conflict, match="ИНН"):
        await register(c.jobs, MOSCOW_TIMEZONE)
    assert (await status(c.jobs))["status"] == "not_registered"


@postgres
async def test_slot_queued_only_once_with_manual_update(db, monkeypatch):
    c, conn = db
    result = await register(c.jobs, MOSCOW_TIMEZONE, start=False)
    ident = result["source_id"]
    await conn.execute(update(sources).where(sources.c.id == ident).values(next_refresh_at=SLOT))
    monkeypatch.setattr(job_store, "now", lambda: SLOT)
    await c.jobs.schedule_due()
    first = await status(c.jobs)
    assert first["next_refresh_at"] == SLOT + WEEK and first["status"] == "queued"
    assert await c.jobs.enqueue(ident, "operator") == first["job_id"]
    await c.jobs.schedule_due()
    assert (await status(c.jobs)) == first
    assert (
        await conn.scalar(select(func.count()).select_from(jobs).where(jobs.c.source_id == ident))
        == 1
    )
