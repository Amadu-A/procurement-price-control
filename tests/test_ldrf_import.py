# tests/test_ldrf_import.py
"""Маршрут обработки ТД ЛД на синтетических снимках без внешнего доступа."""

import secrets
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from pydantic import SecretStr

from app.application.source_ports import SourceAccessError, SourceFormatError, SourcePriceList
from app.composition.container import Container
from app.domain.ldrf import CODE, URL
from app.infrastructure.database import ldrf_import
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.ldrf_registration import snapshot_path

BODY = b'{"products":[{"id":10}]}'
STAMP = datetime(2026, 12, 29, 4, 5, 6, tzinfo=UTC)
SNAPSHOT = dict(
    sha256=sha256(BODY).hexdigest(), size=len(BODY), seconds=1.5, http=200, end=STAMP.isoformat()
)


@pytest.fixture
async def flow(settings, monkeypatch):
    settings.ldrf_openapi_token = SecretStr(secrets.token_hex(24))
    assert "ldrf_openapi_token" not in repr(settings)
    assert "ldrf_openapi_token" not in settings.model_dump()
    app = Container(settings)
    source = dict(
        id=uuid4(),
        revision=4,
        adapter="ldrf",
        code=CODE,
        url=URL,
        full_catalog=True,
        kind="xlsx",
        config={"parser": "ldrf"},
    )
    job = dict(id=uuid4(), source_id=source["id"], kind="refresh", parameters={"ldrf_revision": 4})
    path = snapshot_path(app.storage, SNAPSHOT["sha256"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(BODY)
    rows = MagicMock()
    parsed = SourcePriceList(None, rows, [], {"product_rows": 1, "file_format": "json"}, [], "one")
    parse = Mock(return_value=parsed)
    fetch = Mock(return_value=SNAPSHOT)
    for method in ("begin_ldrf", "save_ldrf_snapshot", "fail_ldrf", "progress", "lock_source"):
        monkeypatch.setattr(app.jobs, method, AsyncMock())
    engine = MagicMock()
    conn = engine.begin.return_value.__aenter__.return_value
    conn.scalar.return_value = job["id"]
    monkeypatch.setattr(app.jobs, "engine", engine)
    latest = AsyncMock(return_value=None)
    monkeypatch.setattr(ldrf_import, "latest", latest)
    monkeypatch.setattr(app.import_store, "accept", AsyncMock())
    monkeypatch.setattr(app.ldrf, "record_connection", AsyncMock(return_value=True))
    monkeypatch.setattr(app.downloader, "download", Mock(side_effect=AssertionError))
    monkeypatch.setattr(app.import_price, "parse", Mock(side_effect=AssertionError))
    monkeypatch.setattr(ldrf_import.ldrf_http, "fetch", fetch)
    monkeypatch.setattr(ldrf_import, "_parse", parse)

    async def execute():
        await app.import_price.execute(job, source, app.jobs.progress)

    try:
        yield SimpleNamespace(
            app=app,
            job=job,
            source=source,
            path=path,
            execute=execute,
            fetch=fetch,
            parse=parse,
            rows=rows,
            conn=conn,
            latest=latest,
        )
    finally:
        await app.engine.dispose()


async def test_real_route_checks_http_before_parsing_and_disposes_rows(flow):
    c = flow.app
    result = flow.parse.return_value

    def parse(path):
        assert path == flow.path
        response = c.ldrf.record_connection.await_args.args[1]
        assert response.ok and response.http_status == 200 and response.checked_at == STAMP
        return result

    flow.parse.side_effect = parse
    await flow.execute()
    c.jobs.begin_ldrf.assert_awaited_once_with(flow.job, flow.source)
    c.jobs.save_ldrf_snapshot.assert_awaited_once_with(flow.job, flow.source, SNAPSHOT)
    flow.fetch.assert_called_once_with(
        c.settings.ldrf_openapi_token, flow.path.parent, max_bytes=32 * 1024**3, read_timeout=330
    )
    c.import_store.accept.assert_awaited_once()
    job, source, parsed, file, report = c.import_store.accept.await_args.args
    assert job == flow.job and source == flow.source and parsed is result
    assert file.staged == flow.path and file.sha256 == SNAPSHOT["sha256"]
    assert file.received_at == STAMP and file.download.url == URL
    assert report["source_revision"] == 4 and report["download_bytes"] == len(BODY)
    assert report["http_status"] == 200 and report["download_seconds"] == 1.5
    flow.rows.close.assert_called_once()
    c.downloader.download.assert_not_called()
    c.import_price.parse.assert_not_called()


async def test_key_missing_is_local_error_and_never_opens_connection(flow):
    flow.app.settings.ldrf_openapi_token = SecretStr("")
    with pytest.raises(SourceAccessError, match="ключ"):
        await flow.execute()
    flow.fetch.assert_not_called()
    flow.app.jobs.begin_ldrf.assert_not_awaited()
    assert not flow.app.ldrf.record_connection.await_args.args[1].ok


@pytest.mark.parametrize("http", [400, 401, 403, 429, 500, None])
async def test_no_retry_on_transport_failure(flow, http):
    flow.fetch.side_effect = SourceAccessError("Отказ", http, retry_after=62)
    with pytest.raises(SourceAccessError):
        await flow.execute()
    assert flow.fetch.call_count == 1
    response = flow.app.ldrf.record_connection.await_args.args[1]
    assert not response.ok and response.http_status == http
    if http == 429:
        flow.app.jobs.fail_ldrf.assert_awaited_once_with(flow.job, flow.source, 62)
    else:
        flow.app.jobs.fail_ldrf.assert_not_awaited()
    flow.app.jobs.save_ldrf_snapshot.assert_not_awaited()
    flow.app.import_store.accept.assert_not_awaited()
    flow.parse.assert_not_called()


@pytest.mark.parametrize("approved", [True, False])
async def test_saved_snapshot_needs_no_token_and_no_network(flow, approved):
    flow.app.settings.ldrf_openapi_token = SecretStr("")
    flow.job["parameters"].update(ldrf_snapshot=SNAPSHOT, ldrf_approved=approved)
    await flow.execute()
    flow.fetch.assert_not_called()
    flow.app.jobs.begin_ldrf.assert_not_awaited()
    flow.app.jobs.save_ldrf_snapshot.assert_not_awaited()
    assert flow.app.ldrf.record_connection.await_count == int(not approved)
    flow.rows.close.assert_called_once()
    assert flow.app.import_store.accept.await_args.args[-1]["ldrf_approved"] == approved


async def test_bad_sha_does_not_trigger_a_second_export(flow):
    flow.path.write_bytes(b"X" * len(BODY))
    flow.job["parameters"]["ldrf_snapshot"] = SNAPSHOT
    with pytest.raises(SourceFormatError, match="контрольной суммой"):
        await flow.execute()
    flow.app.import_store.accept.assert_not_awaited()
    flow.fetch.assert_not_called()
    flow.parse.assert_not_called()


async def test_rollback_reads_only_confirmed_file(flow, monkeypatch):
    c = flow.app
    target = uuid4()
    flow.job["parameters"]["ldrf_rollback"] = str(target)
    previous = AsyncMock(
        return_value={
            **SNAPSHOT,
            "received_at": STAMP,
            "path": str(flow.path.relative_to(c.storage.root)),
            "filename": "ldrf_products.json",
            "origin": "website",
        }
    )
    monkeypatch.setattr(ldrf_import, "_previous", previous)
    monkeypatch.setattr(c.jobs, "engine", MagicMock())
    await flow.execute()
    assert previous.await_args.args[1:] == (flow.source["id"], target)
    assert c.import_store.accept.await_args.args[-1]["restored_from"] == str(target)
    flow.fetch.assert_not_called()
    c.ldrf.record_connection.assert_not_awaited()
    c.jobs.begin_ldrf.assert_not_awaited()
    flow.rows.close.assert_called_once()
    flow.latest.assert_not_awaited()
    assert flow.path.read_bytes() == BODY


async def test_review_retains_file_and_records_reason(flow):
    from app.application.source_ports import LdrfReview

    flow.app.import_store.accept.side_effect = LdrfReview("Проверьте доступ к складам")
    with pytest.raises(LdrfReview):
        await flow.execute()
    assert flow.app.jobs.progress.await_args.kwargs["ldrf_review"] is True
    assert flow.path.read_bytes() == BODY
    flow.rows.close.assert_called_once()
    flow.latest.assert_not_awaited()


@pytest.mark.parametrize("spaces", [False, True])
async def test_release_temporary_file_only_after_commit_with_archive(flow, spaces):
    archive = flow.app.storage.path("sources/ldrf.json")
    archive.parent.mkdir(parents=True, exist_ok=True)
    if spaces:
        archive.write_bytes(BODY + b"\n")
    else:
        archive.hardlink_to(flow.path)
    flow.latest.return_value = {
        "path": "sources/ldrf.json",
        "size": archive.stat().st_size,
        "sha256": sha256(archive.read_bytes()).hexdigest(),
    }
    await flow.execute()
    assert archive.read_bytes().strip() == BODY
    assert not flow.path.exists()


@pytest.mark.parametrize("problem", ["missing", "incomplete", "new_job", "same_path"])
async def test_keeps_only_copy_or_new_job_snapshot(flow, problem):
    archive = flow.app.storage.path("sources/ldrf.json")
    archive.parent.mkdir(parents=True, exist_ok=True)
    if problem == "new_job":
        flow.conn.scalar.return_value = uuid4()
        archive.write_bytes(BODY)
    if problem == "incomplete":
        archive.write_bytes(BODY[:-1])
    if problem == "same_path":
        archive = flow.path
    flow.latest.return_value = {
        "path": str(archive.relative_to(flow.app.storage.root)),
        "size": len(BODY),
    }
    await flow.execute()
    assert flow.path.read_bytes() == BODY


async def test_cleanup_error_after_commit_does_not_change_success(flow, caplog):
    flow.rows.close.side_effect = OSError("private")
    flow.latest.side_effect = TimeoutError("private")
    await flow.execute()
    flow.app.import_store.accept.assert_awaited_once()
    assert "private" not in caplog.text and str(flow.job["id"]) in caplog.text
    assert flow.path.read_bytes() == BODY


async def test_mismatched_job_or_changed_destination_is_rejected(flow):
    flow.source["url"] = "https://other.invalid/"
    with pytest.raises(Conflict):
        await flow.execute()
    flow.source["url"] = URL
    flow.job["kind"] = "upload"
    with pytest.raises(SourceFormatError):
        await flow.execute()
    flow.fetch.assert_not_called()
    flow.app.downloader.download.assert_not_called()
    flow.app.import_price.parse.assert_not_called()
