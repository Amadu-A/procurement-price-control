# tests/test_fiztech_postgres.py
"""Регистрация, расписание, публикация и откат ФИЗТЕХ в отдельной тестовой PostgreSQL."""

import ctypes
import os
from contextlib import asynccontextmanager
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import pypdfium2 as pdfium
import pytest
from sqlalchemy import func, insert, select, update

from app.application.source_ports import SourceDownload, SourceFormatError
from app.composition import container as composition
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.schema import (
    jobs,
    offers,
    price_lists,
    sources,
    suppliers,
    versions,
)
from app.infrastructure.sources.price_formats import PDF_LOCK

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"),
    reason="Нужна отдельная PostgreSQL procurement_quality с применёнными миграциями",
)

_INN = "7017262078"
_KEYS = {"fiztech-gauges", "fiztech-thermometers", "fiztech-equipment", "fiztech-spares"}
_ROOT = Path(".tmp/temp/fiztech")


class _Isolated:
    """Все операции идут через savepoint. Внешняя транзакция всегда откатывается."""

    def __init__(self, connection):
        self.connection = connection

    def execution_options(self, **_):
        return self

    @asynccontextmanager
    async def begin(self):
        async with self.connection.begin_nested():
            yield self.connection

    connect = begin


@pytest.fixture
async def db(settings, monkeypatch):
    settings.postgres_port = int(os.environ["PPC_TEST_POSTGRES_PORT"])
    if test_db := os.getenv("PPC_TEST_POSTGRES_DB"):
        assert test_db.startswith("procurement_quality_")
        settings.postgres_db = test_db
    assert settings.postgres_host == "127.0.0.1" and settings.postgres_user == "procurement_quality"
    engine = composition.database(settings)
    try:
        async with engine.connect() as conn:
            assert await conn.scalar(select(func.current_database())) == settings.postgres_db
            monkeypatch.setattr(composition, "database", lambda _: _Isolated(conn))
            yield composition.Container(settings), conn
            assert conn.in_transaction()
    finally:
        await engine.dispose()


async def _register(c):
    from app.infrastructure.database.fiztech import register

    return await register(c.jobs, c.settings.supplier_timezone)


async def _jobs(conn, ids):
    return (await conn.execute(select(jobs).where(jobs.c.source_id.in_(ids)))).mappings().all()


async def _sources(conn, sid):
    rows = (
        (await conn.execute(select(sources).where(sources.c.supplier_id == sid))).mappings().all()
    )
    assert len(rows) == 4 and {row["code"] for row in rows} == _KEYS
    return {row["code"]: row for row in rows}


async def test_conflicting_title_does_not_merge(db):
    c, conn = db
    await conn.execute(
        insert(suppliers).values(
            id=uuid4(), slug=f"other-{uuid4()}", name="ФИЗТЕХ", inn="7700000001"
        )
    )
    with pytest.raises(Conflict):
        await _register(c)
    assert not await conn.scalar(select(suppliers.c.id).where(suppliers.c.inn == _INN))


async def test_existing_supplier_keeps_uuid_schedule_and_queue(db):
    c, conn = db
    sid = uuid4()
    await conn.execute(
        insert(suppliers).values(
            id=sid, slug=f"existing-{uuid4()}", name="АО «ПО Физтех»", inn=_INN
        )
    )
    assert await _register(c) == sid
    rows = await _sources(conn, sid)
    assert all(
        r["adapter"] == "fiztech"
        and r["enabled"]
        and r["next_refresh_at"]
        and r["refresh_interval_hours"] > 0
        for r in rows.values()
    )
    ids = {r["id"] for r in rows.values()}
    initial = await _jobs(conn, ids)
    assert len(initial) == 4 and {j["source_id"] for j in initial} == ids
    ident = rows["fiztech-spares"]["id"]
    await conn.execute(
        update(sources)
        .where(sources.c.id == ident)
        .values(refresh_interval_hours=0, next_refresh_at=None)
    )
    assert await _register(c) == sid
    after = await _sources(conn, sid)
    assert after["fiztech-spares"]["next_refresh_at"] is None
    assert {r["id"] for r in after.values()} == ids
    assert {j["id"] for j in await _jobs(conn, ids)} == {j["id"] for j in initial}


async def _consume(c, ident):
    job, source = await c.jobs.claim(ident)
    assert await c.jobs.claim(ident) is None
    await c.import_price.execute(job, source, c.jobs.progress)
    await c.import_store.rotate(source["id"])
    result = await c.jobs.get(ident)
    assert result["status"] == "succeeded", result["error"]
    return result["progress"]


async def _snapshot(conn, sid):
    statement = select(offers.c.id, offers.c.product_id, offers.c.current_version_id).where(
        offers.c.supplier_id == sid, offers.c.is_available_in_source
    )
    return set((await conn.execute(statement)).all())


async def _query(conn, c, source):
    products = set()
    for stem, price in (("РШ", 2300), ("ОШ", 2500), ("УШ", 3900)):
        selected = c.catalog.text_matches(f"ТБф-220 IP65 Ø100 U64 {stem}")
        rows = (
            await conn.execute(
                select(
                    offers.c.product_id,
                    versions.c.retail_price,
                    versions.c.currency,
                    versions.c.vat_rate,
                )
                .select_from(offers.join(versions, versions.c.id == offers.c.current_version_id))
                .where(
                    offers.c.source_id == source,
                    offers.c.product_id.in_(selected),
                    offers.c.is_available_in_source,
                )
            )
        ).all()
        assert len(rows) == 1, rows[:4]
        assert tuple(rows[0])[1:] == (price, "RUB", None)
        card = await c.catalog.product(rows[0].product_id)
        facts = {v["name"]: v["value"] for v in card["attributes"]["characteristics"]}
        assert (
            facts["Расположение штока"]
            == {"РШ": "радиальный", "ОШ": "осевой", "УШ": "универсальный"}[stem]
        )
        assert facts["Монтажная длина"] == "U64 мм"
        assert facts["Стекло"] == "многослойное безопасное (SG)"
        assert "fiztech-thermometers" not in facts.values()
        products.add(rows[0].product_id)
    assert len(products) == 3
    for text, price in (
        ("МП3-Уф IP40 Ø100 0-60 кПа РШ", 1060),
        ("МП3-Уф IP54 Ø100 0-60 кПа РШ", 1150),
        ("РМ-ПФ DN32 в сборе", 5100),
        ("Оф100в-1 СтН Импорт", 1550),
    ):
        stmt = (
            select(versions.c.retail_price, offers.c.original_name)
            .select_from(offers.join(versions, versions.c.id == offers.c.current_version_id))
            .where(offers.c.product_id.in_(c.catalog.text_matches(text)))
        )
        matches = (await conn.execute(stmt)).all()
        assert [x[0] for x in matches] == [price], (text, matches)


async def _current(conn, ids):
    rows = await conn.execute(
        select(price_lists.c.source_id, price_lists.c.sha256).where(
            price_lists.c.source_id.in_(ids), price_lists.c.is_current
        )
    )
    return dict(rows.all())


def _edit_equipment_price(original: bytes) -> bytes:
    """Исправление ровно одной цены в копии эталонной редакции в памяти."""
    out = BytesIO()
    with PDF_LOCK, pdfium.PdfDocument(original) as pdf:
        page = pdf[3]
        text = page.get_textpage()
        for index in range(text.count_chars()):
            obj = text.get_textobj(index)
            if obj and obj.extract() == "1250":
                value = (ctypes.c_ushort * 5)(*map(ord, "1275\0"))
                assert pdfium.raw.FPDFText_SetText(obj, value)
                page.gen_content()
                pdf.save(out)
                return out.getvalue()
    raise AssertionError("Нет исходной ячейки цены ОХ28")


async def _recover_missing_pdf(c, gauges, requests, original):
    """Ответ 304 без локальной копии требует повторного GET без валидаторов."""
    previous = await c.import_store.previous(gauges)
    target = c.storage.path(previous["path"])
    assert target.read_bytes() == original
    target.unlink()
    requests.clear()
    report = await _consume(c, await c.jobs.enqueue(gauges, "operator"))
    assert requests == ['"first"', None]
    assert report["unchanged_file"] and report["new_versions"] == 0
    current = await c.import_store.previous(gauges)
    assert current["id"] == previous["id"] and current["path"] == previous["path"]
    assert target.read_bytes() == original


async def _reparse_saved(c, code, ident, calls, monkeypatch):
    from app.infrastructure.database.fiztech import replay

    previous = await c.import_store.previous(ident)
    parse = c.import_price.parse
    parsed = []

    def trace(path, source, checkpoint):
        parsed.append((source["code"], sha256(path.read_bytes()).hexdigest()))
        return parse(path, source, checkpoint)

    calls.clear()
    with monkeypatch.context() as patch:
        patch.setattr(c.import_price, "parse", trace)
        report = await _consume(c, await replay(c, code, "reparse"))
    assert not calls and parsed == [(code, previous["sha256"])]
    assert report["unchanged_file"] and report["new_versions"] == 0
    current = await c.import_store.previous(ident)
    assert current["id"] == previous["id"] and current["path"] == previous["path"]


async def _reject_older_edition(c, ident, monkeypatch):
    """Имитируем редакцию предыдущего месяца у PDF с новой контрольной суммой."""
    parse = c.import_price.parse
    previous = await c.import_store.previous(ident)
    assert previous["summary"]["edition"] == "2026-06"

    def older(path, source, checkpoint):
        assert sha256(path.read_bytes()).hexdigest() != previous["sha256"]
        result = parse(path, source, checkpoint)
        result.counts["edition"] = "2026-05"
        return result

    job, source = await c.jobs.claim(await c.jobs.enqueue(ident, "operator"))
    with monkeypatch.context() as patch:
        patch.setattr(c.import_price, "parse", older)
        with pytest.raises(SourceFormatError, match="Редакция ФИЗТЕХ старше") as error:
            await c.import_price.execute(job, source, c.jobs.progress)
    await c.import_store.finish(job, error=str(error.value))
    assert (await c.jobs.get(job["id"]))["status"] == "failed"
    current = await c.import_store.previous(ident)
    assert current["id"] == previous["id"] and current["summary"] == previous["summary"]


async def test_four_series_refresh_and_rollback(db, monkeypatch):
    from app.infrastructure.database.fiztech import replay

    c, conn = db
    files = {code: _ROOT / (code.removeprefix("fiztech-") + ".pdf") for code in _KEYS}
    if not all(path.exists() for path in files.values()):
        pytest.skip("Нужны четыре контрольных PDF ФИЗТЕХ в .tmp/temp/fiztech/")
    raw = {code: path.read_bytes() for code, path in files.items()}
    calls = []
    gauge_requests = []

    def download(source, path, previous):
        code = source["code"]
        calls.append(code)
        url = f"https://supplier.example/{code}.pdf"
        if code == "fiztech-gauges":
            gauge_requests.append(previous.etag if previous else None)
        if previous and code == "fiztech-gauges":
            assert previous.url == url
            return SourceDownload(url, etag='"first"', not_modified=True)
        path.write_bytes(raw[code])
        return SourceDownload(url, etag='"first"', filename=f"{code}.pdf")

    monkeypatch.setattr(c.import_price.downloader, "download", download)
    count = select(func.count()).select_from(suppliers)
    before = await conn.scalar(count)
    sid = await _register(c)
    assert await _register(c) == sid
    assert await conn.scalar(count) == before + 1
    assert await conn.scalar(select(suppliers.c.inn).where(suppliers.c.id == sid)) == _INN
    rows = await _sources(conn, sid)
    ids = [r["id"] for r in rows.values()]
    initial = await _jobs(conn, ids)
    assert len(initial) == 4
    for job in initial:
        assert job["kind"] == "refresh"
        await _consume(c, job["id"])
    assert sorted(calls) == sorted(_KEYS)
    current = await _current(conn, ids)
    assert current == {rows[k]["id"]: sha256(v).hexdigest() for k, v in raw.items()}
    snapshot = await _snapshot(conn, sid)
    assert snapshot
    await _query(conn, c, rows["fiztech-thermometers"]["id"])
    spare_prices = (
        select(offers.c.original_name, versions.c.retail_price)
        .select_from(offers.join(versions, versions.c.id == offers.c.current_version_id))
        .where(offers.c.source_id == rows["fiztech-spares"]["id"])
    )
    parts = dict((await conn.execute(spare_prices)).all())
    # 7 и 7,00 эквивалентны. Только подтверждённое решение по этому PDF снимает конфликт.
    assert parts["Упор L7 для d.100,160,250"] == 7
    assert parts["Упор L5 для d.40,50,63"] == 7
    summary = await conn.scalar(
        select(price_lists.c.summary).where(price_lists.c.source_id == rows["fiztech-spares"]["id"])
    )
    decision = summary["confirmations"][0]
    assert decision["selected_rub"] == "7" and len(decision["cells"]) == 11
    assert any(v["rub"] == "330" and v["page"] == 7 for v in decision["cells"])
    assert parts["Рукав соединительный СР, МС, L2"] is None
    assert parts["Рукав соединительный СР, СтН, L2"] == 4900
    assert await _register(c) == sid and len(await _jobs(conn, ids)) == 4
    # Просроченная серия автоматически попадает в очередь один раз.
    gauges = rows["fiztech-gauges"]["id"]
    await conn.execute(
        update(sources).where(sources.c.id == gauges).values(next_refresh_at=func.now())
    )
    await c.jobs.schedule_due()
    await c.jobs.schedule_due()
    scheduled = [j for j in await _jobs(conn, ids) if j["actor"] == "scheduler"]
    assert len(scheduled) == 1 and scheduled[0]["source_id"] == gauges
    assert (await _consume(c, scheduled[0]["id"]))["not_modified"]
    assert gauge_requests == [None, '"first"']
    await _recover_missing_pdf(c, gauges, gauge_requests, raw["fiztech-gauges"])
    for ident in ids:
        if ident != gauges:
            job = await c.jobs.enqueue(ident, "operator")
            assert await c.jobs.enqueue(ident, "operator") == job
            assert (await _consume(c, job))["unchanged_file"]
    assert await _snapshot(conn, sid) == snapshot
    assert (
        await conn.scalar(
            select(func.count()).select_from(price_lists).where(price_lists.c.source_id.in_(ids))
        )
        == 4
    )

    code = "fiztech-equipment"
    source_id = rows[code]["id"]
    target = (
        select(offers.c.id, offers.c.product_id, versions.c.retail_price)
        .select_from(offers.join(versions, versions.c.id == offers.c.current_version_id))
        .where(offers.c.source_id == source_id, offers.c.original_name.contains("ОХ28"))
    )
    offer, product, amount = (await conn.execute(target)).one()
    assert amount == 1250
    await _reparse_saved(c, code, source_id, calls, monkeypatch)
    raw[code] = _edit_equipment_price(raw[code])
    await _reject_older_edition(c, source_id, monkeypatch)
    assert await _current(conn, ids) == current and await _snapshot(conn, sid) == snapshot
    assert (await conn.execute(target)).one() == (offer, product, 1250)
    await _consume(c, await c.jobs.enqueue(source_id, "operator"))
    assert (await conn.execute(target)).one() == (offer, product, 1275)
    assert await _current(conn, ids) == {**current, source_id: sha256(raw[code]).hexdigest()}
    links = await conn.scalars(
        select(price_lists.c.path).where(price_lists.c.source_id == source_id)
    )
    paths = set(links)
    assert len(paths) == 2 and all(c.storage.path(p).is_file() for p in paths)
    calls.clear()
    await _consume(c, await replay(c, code, "rollback"))
    assert not calls
    assert await _current(conn, ids) == current
    assert (await conn.execute(target)).one() == (offer, product, 1250)
    assert {r[:2] for r in await _snapshot(conn, sid)} == {r[:2] for r in snapshot}
