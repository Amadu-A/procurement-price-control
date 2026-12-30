# tests/test_kipa_cycle.py
"""Загрузка КИПА целиком через штатные задания в изолированной PostgreSQL."""

import os
from collections import Counter
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

import httpx
import pytest
from sqlalchemy import func, insert, select, update

from app.application.import_profile import import_hashes
from app.application.source_ports import SourceFormatError
from app.composition.container import Container
from app.domain.kipa import HOSTS, PARTS, URL
from app.domain.source_schedule import next_check
from app.infrastructure.database import jobs as job_store
from app.infrastructure.database.enrichment_inputs import inputs
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.schema import (
    enrichment_items,
    jobs,
    offers,
    price_lists,
    products,
    sources,
    suppliers,
    versions,
)
from app.infrastructure.sources import http
from app.infrastructure.storage import digest
from tests.kipa_books import kipa_book
from tests.test_cnp_cycle import _consume, _queued
from tests.test_fiztech_postgres import db as db
from tests.test_grandfar import HEADERS, PUMP, UNITS

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"),
    reason="Нужна отдельная PostgreSQL procurement_quality с применёнными миграциями",
)

_SLOT = datetime(2027, 1, 2, 5, tzinfo=UTC)
_MODELS = {"ЦНК2-1", "МНВ2-10", "МНВН2-10", "ИНК2-8/2", "ИНЛ2-5/2"}
_CHANGED = "ИНЛ2-5/2"


class _Site:
    """Подменён только ответ сервера. Выбор ссылок, загрузка, разбор и приёмка штатные."""

    def __init__(self):
        self.edition = "2026-9"
        self.books = {code: kipa_book(code) for code in PARTS}
        self.calls = Counter()

    def path(self, code):
        return f"/assets/docs/price_KIPA_{code}_{self.edition}.xlsx"

    def __call__(self, request):
        assert request.method == "GET" and request.url.host == "www.kipa.ru"
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if str(request.url) == URL:
            self.calls["page"] += 1
            links = []
            for code, name in PARTS.items():
                title = "серий МНВ и МНВН" if code == "MNV" else f"серии {name}"
                links.append(
                    f'<a href="{self.path(code)}">насосы КИПА {title} ({self.edition})</a>'
                )
            return httpx.Response(
                200, text='<details data-category="catalogs">' + "".join(links) + "</details>"
            )
        code = next(code for code in PARTS if request.url.path == self.path(code))
        self.calls[code] += 1
        return httpx.Response(200, content=self.books[code])


@pytest.fixture
def site(db, monkeypatch):
    c, _ = db
    site = _Site()
    monkeypatch.setattr(http, "PinnedTransport", lambda: httpx.MockTransport(site))
    monkeypatch.setattr(
        type(c.models), "extract_catalog", lambda *_args, **_kwargs: pytest.fail("Запрос к VLM")
    )
    return site


async def _sources(conn):
    supplier, sid, other = uuid4(), uuid4(), uuid4()
    await conn.execute(
        insert(suppliers).values(
            id=supplier,
            slug=f"kipa-{supplier}",
            name="ООО КИПА ЕВРАЗИЯ",
            inn="5047257410",
            kpp="504701001",
        )
    )
    main = dict(
        id=sid,
        supplier_id=supplier,
        code="kipa_equipment",
        name="КИПА",
        kind="xlsx",
        adapter="generic",
        url=URL,
        enabled=True,
        full_catalog=True,
        config=dict(
            parser="kipa_xlsx", allowed_hosts=list(HOSTS), schedule_timezone="Europe/Moscow"
        ),
        refresh_interval_hours=168,
        refresh_time="08:00",
        refresh_weekday=5,
    )
    due = next_check(main, datetime(2026, 12, 29, tzinfo=UTC), "Europe/Moscow")
    assert due == _SLOT
    await conn.execute(insert(sources).values(**main, next_refresh_at=due))
    await conn.execute(
        insert(sources).values(
            id=other,
            supplier_id=supplier,
            code="kipa_grandfar_pumps",
            name="GRANDFAR",
            kind="xlsx",
            adapter="generic",
            enabled=False,
            full_catalog=True,
            config=dict(parser="grandfar_xlsx"),
        )
    )
    return supplier, sid, other


async def _upload(c, sid, data, filename="price_КИПА_2026-2.xlsx"):
    ident = uuid4()
    c.storage.staging(ident).write_bytes(data)
    await c.jobs.enqueue(
        sid,
        "operator",
        job_id=ident,
        filename=filename,
        request_sha256=sha256(data).hexdigest(),
    )
    job, source = await c.jobs.claim(ident)
    assert job["kind"] == "upload"
    await c.import_price.execute(job, source, c.jobs.progress)
    result = await c.jobs.get(ident)
    assert result["status"] == "succeeded", result["error"]
    return result["progress"]


async def _active(conn, sid):
    statement = (
        select(
            offers.c.id,
            offers.c.product_id,
            offers.c.current_version_id,
            offers.c.source_item_key,
            offers.c.mpn_raw,
            offers.c.original_name,
            offers.c.characteristic_extraction,
            offers.c.is_available_in_source,
            products.c.name,
            versions.c.listed_price,
            versions.c.currency,
            versions.c.price_quantity,
            versions.c.price_unit,
            versions.c.vat_mode,
            versions.c.vat_rate,
            versions.c.source_terms,
        )
        .join_from(offers, versions, versions.c.id == offers.c.current_version_id)
        .join(products, products.c.id == offers.c.product_id)
        .where(offers.c.source_id == sid)
    )
    return {row.source_item_key: row for row in (await conn.execute(statement)).all()}


async def _no_vlm(conn, supplier, rows):
    ids = {row.product_id for row in rows.values()}
    assert len(ids) == len(_MODELS)
    assert all(row.characteristic_extraction is None for row in rows.values())
    assert not await inputs(conn, ids, supplier, all_offers=True)
    assert not await conn.scalar(
        select(enrichment_items.c.product_id).where(enrichment_items.c.product_id.in_(ids))
    )


async def _refresh(c, conn, sid):
    ident = await c.jobs.enqueue(sid, "operator")
    result = await _consume(c, conn, ident)
    await c.import_store.rotate(sid)
    return result


async def test_one_weekly_job_operator_race_restart_and_unchanged_files(db, site):
    c, conn = db
    supplier, sid, other = await _sources(conn)
    with patch.object(job_store, "now", lambda: _SLOT - timedelta(minutes=1)):
        await c.jobs.schedule_due()
        assert not await _queued(conn, sid)
    with patch.object(job_store, "now", lambda: _SLOT):
        await c.jobs.schedule_due()
        [ident] = await _queued(conn, sid)
        c = Container(c.settings)
        await c.jobs.schedule_due()
        assert await _queued(conn, sid) == [ident]
        assert await c.jobs.enqueue(sid, "operator") == ident
        assert not await _queued(conn, other)
    assert await conn.scalar(select(jobs.c.actor).where(jobs.c.id == ident)) == "scheduler"
    await _consume(c, conn, ident)
    with patch.object(job_store, "now", lambda: _SLOT):
        await c.jobs.schedule_due()
        assert not await _queued(conn, sid)
    assert (await c.catalog.get_source(sid))["next_refresh_at"] == _SLOT + timedelta(weeks=1)
    original = await c.import_store.previous(sid)
    assert original["origin"] == "website" and original["price_date"] is None
    assert digest(c.storage.path(original["path"])) == original["sha256"]
    manifest = original["summary"]["kipa"]
    assert manifest["url"] == URL and manifest["edition"] == site.edition
    assert set(manifest["files"]) == set(PARTS)
    assert len(manifest["fingerprint"]) == 64
    for code, item in manifest["files"].items():
        assert item["sha256"] == sha256(site.books[code]).hexdigest()
        assert item["url"].endswith(site.path(code))
        assert item["rows"] == item["models"] == (2 if code == "MNV" else 1)
    rows = await _active(conn, sid)
    assert set(rows) == _MODELS
    for key, row in rows.items():
        assert key == row.mpn_raw and key in row.original_name
        assert row.listed_price == 100 and row.currency == "USD"
        assert row.price_quantity == 1 and row.price_unit == "шт."
        assert row.vat_mode == "included" and row.vat_rate is None
        assert row.source_terms["single_gross_price"] and row.is_available_in_source
    await _no_vlm(conn, supplier, rows)
    assert (await _refresh(c, conn, sid))["unchanged_file"]
    assert (await c.import_store.previous(sid))["id"] == original["id"]
    assert await _active(conn, sid) == rows
    assert site.calls == {key: 2 for key in ("page", *PARTS)}
    repacked = BytesIO(site.books["CNK"])
    with ZipFile(repacked, "a") as archive:
        archive.comment = b"New wrapper"
    site.books["CNK"] = repacked.getvalue()
    await _refresh(c, conn, sid)
    assert await _active(conn, sid) == rows


async def test_manual_upgrade_same_bytes_retains_identity_and_grandfar(db, site, xlsx):
    c, conn = db
    supplier, sid, other = await _sources(conn)
    await _upload(c, other, xlsx([HEADERS, UNITS, PUMP]), "grandfar.xlsx")
    independent = await _active(conn, other)
    assert len(independent) == 1
    data = kipa_book()
    await _upload(c, sid, data)
    manual = (await _active(conn, sid))["МНВ2-10"]
    await conn.execute(
        update(products).where(products.c.id == manual.product_id).values(name="Название закупщика")
    )
    initial = await _active(conn, sid)
    previous = await c.import_store.previous(sid)
    legacy = import_hashes(await c.catalog.get_source(sid), "kipa-xlsx-v1")
    await conn.execute(
        update(price_lists)
        .where(price_lists.c.id == previous["id"])
        .values(parser_version="kipa-xlsx-v1", summary={**previous["summary"], **legacy})
    )
    item = initial[_CHANGED]
    await conn.execute(
        update(offers).where(offers.c.id == item.id).values(original_name="Насос " + _CHANGED)
    )
    await conn.execute(
        update(products).where(products.c.id == item.product_id).values(name="Насос " + _CHANGED)
    )
    upgrade = await _upload(c, sid, data)
    assert upgrade["import_profile_hash"] != legacy["import_profile_hash"]
    assert upgrade["key_profile_hash"] == legacy["key_profile_hash"]
    assert upgrade["new_offers"] == upgrade["new_products"] == 0
    restored = await _active(conn, sid)
    assert restored == initial
    await _no_vlm(conn, supplier, restored)
    assert (await _upload(c, sid, data))["unchanged_file"]
    assert not site.calls
    await _refresh(c, conn, sid)
    assert await _active(conn, sid) == restored
    assert await _active(conn, other) == independent


async def test_one_price_changes_partial_and_older_rejected_restore_offline(db, site):
    from app.infrastructure.database.kipa_import import restore

    c, conn = db
    _, sid, _ = await _sources(conn)
    await _refresh(c, conn, sid)
    previous = await c.import_store.previous(sid)
    before = await _active(conn, sid)
    site.edition = "2026-10"
    site.books["INL"] = kipa_book("INL", price=125)
    assert (await _refresh(c, conn, sid))["new_versions"] == 1
    current = await c.import_store.previous(sid)
    rows = await _active(conn, sid)
    assert current["id"] != previous["id"] and rows[_CHANGED].listed_price == 125
    for code, row in rows.items():
        assert row[:2] == before[code][:2]
        assert (row.current_version_id != before[code].current_version_id) == (code == _CHANGED)
    for edition, data in (
        ("2026-9", kipa_book("INL", price=99)),
        ("2026-10", b"PK-broken"),
        ("2026-10", kipa_book("INK", price=75)),
    ):
        site.edition, site.books["INL"] = edition, data
        ident = await c.jobs.enqueue(sid, "operator")
        job, source = await c.jobs.claim(ident)
        with pytest.raises(SourceFormatError) as caught:
            await c.import_price.execute(job, source, c.jobs.progress)
        await c.import_store.finish(job, error=str(caught.value))
        assert (await c.jobs.get(ident))["status"] == "failed"
        assert (await c.import_store.previous(sid))["id"] == current["id"]
        assert await _active(conn, sid) == rows
    no_network = site.calls.copy()
    ident = await restore(c.jobs, previous["id"])
    await _consume(c, conn, ident)
    assert site.calls == no_network
    final = await _active(conn, sid)
    assert set(final) == _MODELS
    assert all(row[:2] == before[key][:2] and row.listed_price == 100 for key, row in final.items())
    assert (await c.import_store.previous(sid))["sha256"] == previous["sha256"]
    assert (
        await conn.scalar(
            select(func.count())
            .select_from(versions)
            .where(versions.c.offer_id == before[_CHANGED].id)
        )
        >= 2
    )


async def test_source_revision_changed_during_download_blocks_acceptance(db, site):
    c, conn = db
    _, sid, _ = await _sources(conn)
    job, source = await c.jobs.claim(await c.jobs.enqueue(sid, "operator"))
    await conn.execute(
        update(sources).where(sources.c.id == sid).values(revision=sources.c.revision + 1)
    )
    with pytest.raises(Conflict):
        await c.import_price.execute(job, source, c.jobs.progress)
    assert not await c.import_store.previous(sid)
    assert not await _active(conn, sid)


async def test_connect_existing_source_without_resetting_manual_settings(db, site, monkeypatch):
    c, conn = db
    pid, sid, _ = await _sources(conn)
    await conn.execute(
        update(sources)
        .where(sources.c.id == sid)
        .values(
            full_catalog=False,
            enabled=False,
            url=None,
            refresh_interval_hours=0,
            next_refresh_at=None,
            config={"parser": "kipa_xlsx", "structured_only": True},
        )
    )
    source = await c.catalog.get_source(sid)
    settings = dict(
        url=URL, enabled=True, refresh_weekday=5, refresh_interval_hours=168, refresh_time="08:00"
    )
    change = await c.connections.prepare(source, settings, check=True)
    await c.catalog.change_source(change, "operator", supplier_id=pid)
    saved = await c.catalog.get_source(sid)
    assert saved["connection_ok"] and saved["connection_http_status"] == 200
    assert saved["next_refresh_at"].hour == 5 and saved["next_refresh_at"].weekday() == 5
    assert not saved["full_catalog"] and saved["config"]["structured_only"]
    check = await c.connections.check(sid, {})
    assert check.ok and check.kipa["edition"] == site.edition
    assert site.calls == {"page": 2}
    assert not await c.import_store.previous(sid)
    monkeypatch.setattr(
        http,
        "PinnedTransport",
        lambda: httpx.MockTransport(
            lambda req: httpx.Response(200, text="<html>Пустая страница</html>")
        ),
    )
    failed = await c.connections.check(sid, {})
    assert not failed.ok and failed.http_status == 200 and "нет ссылки" in failed.error
    assert (await c.catalog.get_source(sid))["connection_ok"] is False
    with pytest.raises(Conflict):
        await c.jobs.enqueue(sid, "operator", idempotency_key="spec-no-download")


async def test_one_missing_series_is_checked_against_previous_models(db, site):
    c, conn = db
    _, sid, _ = await _sources(conn)
    await _refresh(c, conn, sid)
    accepted = await c.import_store.previous(sid)
    before = await _active(conn, sid)
    from tests.kipa_books import kipa_workbook

    book = kipa_workbook("CNK")
    book.active["B6"] = "ЦНК9-42"
    output = BytesIO()
    book.save(output)
    site.books["CNK"] = output.getvalue()
    job, source = await c.jobs.claim(await c.jobs.enqueue(sid, "operator"))
    with pytest.raises(SourceFormatError, match="ЦНК .*совпало 0"):
        await c.import_price.execute(job, source, c.jobs.progress)
    assert (await c.import_store.previous(sid))["id"] == accepted["id"]
    assert await _active(conn, sid) == before
