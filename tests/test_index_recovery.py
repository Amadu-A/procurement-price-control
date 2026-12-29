# tests/test_index_recovery.py
"""Возобновление поколения и автоматическая доставка после отказа обработчика."""

import os
from contextlib import nullcontext
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, insert, select, update

from app.application.specification_name_matching import SearchUnavailable
from app.infrastructure.database.jobs import Conflict, NotFound
from app.infrastructure.database.schema import index_changes, jobs, outbox
from app.workers.imports import process, schedule_index_sync
from tests.test_fiztech_postgres import db as db

postgres = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна изолированная база PostgreSQL"
)


@pytest.mark.parametrize(
    ("error", "reason", "retryable"),
    [
        (SearchUnavailable("Не отвечает Qdrant"), "Не отвечает Qdrant", True),
        (ValueError("Устаревший курсор"), "Устаревший курсор", False),
        (RuntimeError("закрытые сведения"), "Внутренняя ошибка индексации", False),
        (Conflict("Утрачена аренда"), None, False),
    ],
)
async def test_worker_handles_index_error_without_blocking_consumer(
    error, reason, retryable, caplog
):
    job = dict(id=uuid4(), kind="product_index")
    worker = SimpleNamespace(
        terms=AsyncMock(),
        jobs=SimpleNamespace(claim=AsyncMock(return_value=(job, {}))),
        indexing=SimpleNamespace(execute=AsyncMock(side_effect=error)),
        spec_jobs=SimpleNamespace(index_error=AsyncMock(side_effect=Conflict("Смена аренды"))),
    )
    message = SimpleNamespace(body=str(job["id"]).encode(), process=lambda **kw: nullcontext())
    await process(worker, message)
    if reason:
        worker.spec_jobs.index_error.assert_awaited_once_with(job, reason, retryable=retryable)
    else:
        worker.spec_jobs.index_error.assert_not_awaited()
    assert "закрытые сведения" not in caplog.text


async def test_scheduler_rechecks_queue_after_alias_outage_and_competing_start():
    worker = SimpleNamespace(
        spec_catalog=SimpleNamespace(changes=AsyncMock(return_value=[uuid4()])),
        spec_jobs=SimpleNamespace(
            latest_index=AsyncMock(side_effect=[{"status": "queued"}, None, None, None, None]),
            create=AsyncMock(side_effect=[Conflict(), uuid4()]),
        ),
        vectors=SimpleNamespace(
            alias="active",
            alias_target=AsyncMock(side_effect=[None, SearchUnavailable(), "current", "current"]),
        ),
    )
    for _ in range(5):
        await schedule_index_sync(worker)
    assert worker.spec_jobs.create.await_count == 2
    worker.spec_jobs.create.assert_awaited_with(
        "scheduler", "product_index", {"mode": "sync"}, None, ""
    )


async def _start(c, mode="full"):
    ident = await c.spec_jobs.create("tester", "product_index", {"mode": mode}, None, "")
    return (await c.jobs.claim(ident))[0]


@postgres
async def test_bounded_retries_resume_committed_cursor_and_same_outbox(db):
    c, conn = db
    repo = c.spec_jobs
    job = await _start(c)
    ident, cursor = job["id"], str(uuid4())
    await repo.pulse(job, phase="verify", cursor=cursor, processed=123, collection="stage")
    for attempt in range(1, 4):
        assert job["attempts"] == attempt
        job["progress"]["cursor"] = "неподтверждённое изменение"
        await conn.execute(
            update(outbox).where(outbox.c.job_id == ident).values(sent_at=func.now())
        )
        await repo.index_error(job, "Проблема Qdrant", retryable=True)
        row = await repo.get(ident, "tester", "product_index")
        p = row["progress"]
        assert p["cursor"] == cursor and p["processed"] == 123 and p["phase"] == "verify"
        assert p["index_retries"] == min(attempt, 2)
        assert await repo.last_index_error() == "Проблема Qdrant"
        if attempt < 3:
            assert row["status"] == "queued"
            assert (
                row["retry_at"] - datetime.fromisoformat(p["last_index_error_at"])
            ).total_seconds() == 2**attempt
            assert await c.jobs.claim(ident) is None
            assert (
                await conn.scalar(select(outbox.c.sent_at).where(outbox.c.job_id == ident)) is None
            )
            await conn.execute(update(jobs).where(jobs.c.id == ident).values(retry_at=func.now()))
            job, _ = await c.jobs.claim(ident)
    assert row["status"] == "failed" and row["error"] and row["finished_at"]
    await conn.execute(delete(outbox).where(outbox.c.job_id == ident))
    assert await repo.resume_index(ident) == ident
    assert await repo.resume_index(ident) == ident
    assert await conn.scalar(select(outbox.c.job_id).where(outbox.c.job_id == ident)) == ident
    resumed, _ = await c.jobs.claim(ident)
    assert await repo.resume_index(ident) == ident
    assert await c.jobs.claim(ident) is None
    assert resumed["attempts"] == 1 and resumed["started_at"] == job["started_at"]
    assert resumed["progress"]["index_resumes"] == 1
    assert resumed["progress"]["cursor"] == cursor
    assert resumed["error"] is None and resumed["finished_at"] is None
    with pytest.raises(Conflict):
        await repo.index_error(job, "Старый исполнитель", retryable=False)
    await repo.finish(resumed, resumed["progress"])
    with pytest.raises(Conflict):
        await repo.resume_index(ident)


@postgres
async def test_worker_restart_recovers_expired_index_and_schedules_following_sync(db):
    c, conn = db
    c.vectors = SimpleNamespace(alias="active", alias_target=AsyncMock(return_value="current"))
    await conn.execute(insert(index_changes).values(product_id=uuid4()))
    job = await _start(c)
    ident = job["id"]
    await c.spec_jobs.pulse(job, cursor=str(uuid4()), phase="verify", processed=20)
    await conn.execute(
        update(jobs).where(jobs.c.id == ident).values(lease_until=func.now() - timedelta(seconds=1))
    )
    await c.jobs.recover()
    await schedule_index_sync(c)
    assert (await c.spec_jobs.latest_index(active=True))["id"] == ident
    resumed, _ = await c.jobs.claim(ident)
    assert resumed["lease_token"] != job["lease_token"]
    assert resumed["progress"]["cursor"] == job["progress"]["cursor"]
    with pytest.raises(Conflict):
        await c.spec_jobs.finish(job, {})
    await c.spec_jobs.finish(resumed, resumed["progress"])
    await schedule_index_sync(c)
    assert (await c.spec_jobs.latest_index(active=True))["parameters"] == {"mode": "sync"}


@postgres
@pytest.mark.parametrize("outcome", ["succeeded", "failed", "cancelled"])
async def test_sync_returns_after_full_and_later_full_protects_generation(db, outcome):
    c, conn = db
    await conn.execute(insert(index_changes).values(product_id=uuid4()))
    c.vectors = SimpleNamespace(alias="active", alias_target=AsyncMock(return_value="old"))
    repo = c.spec_jobs
    full = await _start(c)
    await schedule_index_sync(c)
    c.vectors.alias_target.assert_not_awaited()
    if outcome == "failed":
        await repo.index_error(full, "Потерян доступ", retryable=False)
    elif outcome == "succeeded":
        await repo.finish(full, {"collection": "old"})
    else:
        await conn.execute(update(jobs).where(jobs.c.id == full["id"]).values(status="cancelled"))
    await schedule_index_sync(c)
    pending = await repo.latest_index(active=True)
    assert pending["parameters"] == {"mode": "sync"}
    with pytest.raises(Conflict):
        await repo.resume_index(full["id"])
    with pytest.raises(NotFound):
        await repo.resume_index(pending["id"])
    sync, _ = await c.jobs.claim(pending["id"])
    await repo.finish(sync, {"collection": "old"})
    if outcome == "failed":
        assert await repo.resume_index(full["id"]) == full["id"]
        assert (await repo.latest_index())["id"] == full["id"]
        resumed, _ = await c.jobs.claim(full["id"])
        await repo.index_error(resumed, "Отказ проверки", retryable=False)
        newer = await _start(c)
        await repo.finish(newer, {"collection": "new"})
        with pytest.raises(Conflict, match="более новая"):
            await repo.resume_index(full["id"])


@postgres
async def test_last_sync_only_for_actual_target_and_latest_error(db):
    c, _ = db
    repo = c.spec_jobs
    target = uuid4().hex
    assert await repo.last_sync(None) is None
    assert await repo.last_sync(target) is None
    for mode in ("full", "sync"):
        job = await _start(c, mode)
        await repo.finish(job, {"collection": target})
        row = await repo.get(job["id"], "tester", "product_index")
        moment = row["finished_at"]
        assert await repo.last_sync(target) == moment
    await repo.finish(await _start(c, "sample"), {"collection": target})
    await repo.index_error(await _start(c), "Сбой", retryable=False)
    await repo.finish(await _start(c), {"collection": uuid4().hex})
    assert await repo.last_sync(target) == moment
    assert await repo.last_index_error() == "Сбой"
