# tests/test_listing_worker.py
"""Автономная работа очереди, остановка обхода и повторная уборка без Grid и сети."""

import asyncio
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from app.infrastructure.database.jobs import Conflict
from app.infrastructure.storage import Storage
from app.workers import imports


async def test_worker_releases_queue_and_awaits_cancelled_listing(monkeypatch):
    events = []
    started = asyncio.Event()
    lose_lease = asyncio.Event()

    async def pulse():
        await lose_lease.wait()
        raise Conflict("Уже отменено")

    @asynccontextmanager
    async def exclusive(job):
        events.append("lock")
        try:
            yield pulse
        finally:
            events.append("unlock")

    async def execute(container, job, source):
        if not job["parameters"].get("listing"):
            events.append("other")
            return
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            events.append("close")

    async def clock(seconds):
        assert seconds == 5

    def message(ident):
        return SimpleNamespace(body=str(ident).encode(), process=lambda **kw: nullcontext())

    first, other = uuid4(), uuid4()
    worker = SimpleNamespace(
        terms=SimpleNamespace(pin=AsyncMock()),
        jobs=SimpleNamespace(
            claim=AsyncMock(
                side_effect=[
                    (dict(id=first, kind="refresh", parameters={"listing": True}), {}),
                    (dict(id=other, kind="refresh", parameters={}), {}),
                ]
            )
        ),
        listings=SimpleNamespace(exclusive=exclusive),
    )
    monkeypatch.setattr(imports, "run_import", execute)
    monkeypatch.setattr(imports.asyncio, "sleep", clock)
    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        await imports.process(worker, message(first), tasks)
        await started.wait()
        await imports.process(worker, message(other), tasks)
        assert events == ["lock", "other"]
        lose_lease.set()
    assert events == ["lock", "other", "close", "unlock"]


async def test_retry_orphan_cleanup(tmp_path, monkeypatch, caplog):
    ident, token = uuid4(), uuid4()
    storage = Storage(tmp_path)
    stale = storage.staging(ident).with_suffix(f".{token}.jsonl")
    other = stale.with_name("another.job.jsonl")
    stale.write_text("{}", encoding="utf-8")
    other.write_text("{}", encoding="utf-8")
    grid = AsyncMock(side_effect=[TimeoutError(), None])
    worker = SimpleNamespace(
        storage=storage,
        listings=SimpleNamespace(orphaned=AsyncMock(return_value=True)),
        listing_adapters={"test": SimpleNamespace(cleanup=grid)},
    )
    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "unlink", Mock(side_effect=PermissionError()))
        await imports.cleanup_listings(worker)
    assert stale.exists() and "PermissionError" in caplog.text and "TimeoutError" in caplog.text
    worker.listings.orphaned.assert_awaited_once_with(ident, token)
    await imports.cleanup_listings(worker)
    assert not stale.exists() and other.exists() and grid.await_count == 2
