# tests/test_ldrf_jobs.py
"""Выдача разрешения на экспорт ЛД, восстановление и локальные операции без сети."""

import os
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy import func, insert, select, update

from app.domain.source_schedule import MOSCOW_TIMEZONE
from app.infrastructure.database import jobs as job_store
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.ldrf_registration import register, replay, snapshot_path, status
from app.infrastructure.database.schema import jobs, price_lists, sources
from tests.test_fiztech_postgres import db as db

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"),
    reason="Нужна отдельная PostgreSQL procurement_quality с применёнными миграциями",
)

BODY = b'{"products":[{}]}'
SNAPSHOT = {
    "sha256": sha256(BODY).hexdigest(),
    "http": 200,
    "size": len(BODY),
    "seconds": 2.5,
    "end": "2026-12-29T04:05:06+00:00",
}


async def _expire(c, conn, job):
    await conn.execute(
        update(jobs)
        .where(jobs.c.id == job["id"])
        .values(lease_until=datetime.now(UTC) - timedelta(minutes=2))
    )
    await c.jobs.recover()


async def test_attempt_persists_through_progress_finish_and_429(db, monkeypatch):
    c, conn = db
    c.jobs.timeout = 70
    result = await register(c.jobs, MOSCOW_TIMEZONE)
    jid, sid = result["job_id"], result["source_id"]
    job, source = await c.jobs.claim(jid)
    assert job["lease_until"] >= job["started_at"] + timedelta(hours=1)
    assert not await c.jobs.claim(jid)
    for fields in (
        {"offer_id": uuid4()},
        {"filename": "other.xlsx"},
        {"idempotency_key": "spec-calculation"},
        {"bootstrap": True},
    ):
        with pytest.raises(Conflict):
            await c.jobs.enqueue(sid, "operator", **fields)
    start = datetime.now(UTC)
    monkeypatch.setattr(job_store, "now", lambda: start)
    await c.jobs.begin_ldrf(job, source)
    await c.jobs.progress(job, stage="Чтение ответа", ldrf_not_before="постороннее")
    saved = (await c.jobs.get(jid))["progress"]
    assert datetime.fromisoformat(saved["ldrf_attempted_at"]) == start
    assert datetime.fromisoformat(saved["ldrf_not_before"]) == start + timedelta(seconds=13)
    with pytest.raises(Conflict, match="Повторный"):
        await c.jobs.begin_ldrf(job, source)
    await c.jobs.fail_ldrf(job, source, 73)
    assert not await c.jobs.defer_refresh(job, source["revision"], "HTTP 429", 73)
    await c.import_store.finish(job, error="HTTP 429")
    assert (await c.jobs.get(jid))["status"] == "failed"
    monkeypatch.setattr(job_store, "now", lambda: start + timedelta(seconds=72))
    with pytest.raises(Conflict, match="доступен"):
        await c.jobs.enqueue(sid, "operator")
    monkeypatch.setattr(job_store, "now", lambda: start + timedelta(seconds=73))
    nxt, current = await c.jobs.claim(await c.jobs.enqueue(sid, "operator"))
    await c.jobs.begin_ldrf(nxt, current)
    await c.import_store.finish(nxt, summary={"unchanged_file": True})
    progress = (await c.jobs.get(nxt["id"]))["progress"]
    assert progress["unchanged_file"] and progress["ldrf_attempted_at"]
    assert not await c.jobs.claim(nxt["id"])
    assert (await status(c.jobs))["next_refresh_at"] == result["next_refresh_at"]


@pytest.mark.parametrize("damage", ["revision", "lease", "adapter", "url", "owner"])
async def test_cannot_start_after_profile_or_lease_change(db, damage):
    c, conn = db
    result = await register(c.jobs, MOSCOW_TIMEZONE)
    job, source = await c.jobs.claim(result["job_id"])
    if damage == "lease":
        await conn.execute(
            update(jobs).where(jobs.c.id == job["id"]).values(lease_until=func.now())
        )
    elif damage == "owner":
        source["supplier_id"] = uuid4()
    else:
        values = {"revision": 777, "adapter": "generic", "url": "https://other.invalid/"}
        await conn.execute(
            update(sources).where(sources.c.id == source["id"]).values({damage: values[damage]})
        )
    with pytest.raises(Conflict):
        await c.jobs.begin_ldrf(job, source)
    assert "ldrf_attempted_at" not in (await c.jobs.get(job["id"]))["progress"]
    if damage == "lease":
        with pytest.raises(Conflict, match="Аренда"):
            await c.jobs.progress(job, stage="Просроченная попытка")


async def test_changed_source_before_delivery_is_never_passed_to_generic_client(db):
    c, conn = db
    result = await register(c.jobs, MOSCOW_TIMEZONE)
    await conn.execute(
        update(sources)
        .where(sources.c.id == result["source_id"])
        .values(adapter="generic", code="other", config={}, url="https://other.invalid/")
    )
    assert not await c.jobs.claim(result["job_id"])
    assert (await c.jobs.get(result["job_id"]))["status"] == "failed"


@pytest.mark.parametrize("saved", [False, True])
async def test_recovery_can_only_replay_complete_local_snapshot(db, saved):
    c, conn = db
    result = await register(c.jobs, MOSCOW_TIMEZONE)
    job, source = await c.jobs.claim(result["job_id"])
    await c.jobs.begin_ldrf(job, source)
    if saved:
        await c.jobs.save_ldrf_snapshot(job, source, SNAPSHOT)
        with pytest.raises(Conflict):
            await c.jobs.save_ldrf_snapshot(job, source, SNAPSHOT)
    await _expire(c, conn, job)
    with pytest.raises(Conflict):
        await c.jobs.begin_ldrf(job, source)
    if not saved:
        assert not await c.jobs.claim(job["id"])
        assert (await c.jobs.get(job["id"]))["status"] == "failed"
        return
    retry, source = await c.jobs.claim(job["id"])
    assert retry["lease_token"] != job["lease_token"]
    assert retry["parameters"]["ldrf_snapshot"] == SNAPSHOT
    with pytest.raises(Conflict):
        await c.jobs.begin_ldrf(retry, source)


@pytest.mark.parametrize("seconds", [0, -5])
async def test_manual_refresh_at_or_across_calendar_slot_consumes_it_once(db, monkeypatch, seconds):
    c, conn = db
    result = await register(c.jobs, MOSCOW_TIMEZONE, start=False)
    sid, slot = result["source_id"], result["next_refresh_at"]
    monkeypatch.setattr(job_store, "now", lambda: slot + timedelta(seconds=seconds))
    jid = await c.jobs.enqueue(sid, "operator")
    job, source = await c.jobs.claim(jid)
    monkeypatch.setattr(job_store, "now", lambda: slot)
    await c.jobs.begin_ldrf(job, source)
    await c.jobs.schedule_due()
    await c.import_store.finish(job, error="Ошибка сети")
    await c.jobs.schedule_due()
    assert (await status(c.jobs))["next_refresh_at"] == slot + timedelta(weeks=1)
    assert (
        await conn.scalar(select(func.count()).select_from(jobs).where(jobs.c.source_id == sid))
        == 1
    )


async def test_bootstrap_snapshot_and_approved_review_are_local(db):
    c, conn = db
    result = await register(c.jobs, MOSCOW_TIMEZONE, initial=SNAPSHOT)
    repeat = await register(c.jobs, MOSCOW_TIMEZONE, initial={**SNAPSHOT, "size": 45})
    assert result == repeat
    job, source = await c.jobs.claim(result["job_id"])
    assert job["parameters"]["ldrf_snapshot"] == SNAPSHOT
    assert not job["filename"] and "ldrf_snapshot" not in job["progress"]
    with pytest.raises(Conflict, match="Повторный"):
        await c.jobs.begin_ldrf(job, source)
    await c.jobs.progress(job, stage="Недостаточная полнота", ldrf_review=True)
    await c.import_store.finish(job, error="Недостаточная полнота")
    with pytest.raises(Conflict, match="контрольной суммой"):
        await replay(c, "accept", job["id"])
    path = snapshot_path(c.storage, SNAPSHOT["sha256"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"X" * len(BODY))
    with pytest.raises(Conflict, match="контрольной суммой"):
        await replay(c, "accept", job["id"])
    path.write_bytes(BODY)
    jid = await replay(c, "accept", job["id"])
    with pytest.raises(Conflict, match="выполняется"):
        await replay(c, "accept", job["id"])
    retry, source = await c.jobs.claim(jid)
    assert retry["parameters"]["ldrf_approved"] is True
    assert retry["parameters"]["ldrf_snapshot"] == SNAPSHOT
    with pytest.raises(Conflict, match="Повторный"):
        await c.jobs.begin_ldrf(retry, source)
    await c.import_store.finish(retry, error="Ошибка публикации")
    with pytest.raises(Conflict, match="другое обновление"):
        await replay(c, "accept", job["id"])


@pytest.mark.parametrize("extra", [{"path": "invalid"}, {"size": 0}, {"http": 500}])
async def test_invalid_metadata_does_not_create_an_import(db, extra):
    c, _ = db
    with pytest.raises(Conflict):
        await register(c.jobs, MOSCOW_TIMEZONE, initial={**SNAPSHOT, **extra})
    assert (await status(c.jobs))["status"] == "not_registered"


async def test_reject_approval_of_ordinary_failed_request(db):
    c, conn = db
    result = await register(c.jobs, MOSCOW_TIMEZONE)
    job, source = await c.jobs.claim(result["job_id"])
    await c.jobs.begin_ldrf(job, source)
    await c.import_store.finish(job, error="Сеть недоступна")
    with pytest.raises(Conflict, match="спорного"):
        await replay(c, "accept", job["id"])


async def test_rollback_only_previous_confirmed_copy(db):
    c, conn = db
    result = await register(c.jobs, MOSCOW_TIMEZONE, start=False)
    sid = result["source_id"]
    old, chosen, current = uuid4(), uuid4(), uuid4()
    for pid in (old, chosen, current):
        body = pid.bytes
        path = f"sources/{sid}/{pid}.json"
        target = c.storage.path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
        job_id = uuid4()
        await conn.execute(
            insert(jobs).values(
                id=job_id, source_id=sid, kind="refresh", actor="operator", status="succeeded"
            )
        )
        await conn.execute(
            insert(price_lists).values(
                id=pid,
                job_id=job_id,
                source_id=sid,
                sha256=sha256(body).hexdigest(),
                filename="catalog.json",
                path=path,
                origin="website",
                size=len(body),
                is_current=pid == current,
                received_at=func.now(),
                parser_version="ldrf",
                summary={},
            )
        )
    for forbidden in (old, current, uuid4()):
        with pytest.raises(Conflict, match="предыдущий"):
            await replay(c, "rollback", forbidden)
    jid = await replay(c, "rollback", chosen)
    job, source = await c.jobs.claim(jid)
    assert job["parameters"]["ldrf_rollback"] == str(chosen)
    with pytest.raises(Conflict, match="Повторный"):
        await c.jobs.begin_ldrf(job, source)
    await _expire(c, conn, job)
    retry, source = await c.jobs.claim(jid)
    assert retry["parameters"]["ldrf_rollback"] == str(chosen)
    with pytest.raises(Conflict, match="Повторный"):
        await c.jobs.begin_ldrf(retry, source)
