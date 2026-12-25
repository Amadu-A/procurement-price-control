# tests/test_catalog_stats.py
"""Регрессии живой выдачи, числа SQL и независимой минутной публикации."""

import asyncio
import os
from uuid import UUID, uuid4

import httpx
import pytest
from lxml import html
from sqlalchemy import event, func, text, update

from app.infrastructure.database import catalog_stats as stats
from app.infrastructure.database.schema import offers, products, suppliers, versions
from app.main import create_app
from tests.test_active_catalog import _add, _offer, _series
from tests.test_fiztech_postgres import db as db

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная PostgreSQL"
)


async def _book(conn):
    sid = await _add(conn, suppliers, name="Проверка " + uuid4().hex, slug=uuid4().hex)
    return await _series(conn, sid)


async def _item(conn):
    return await _add(
        conn, products, name="Одинаковое имя", attributes={}, identity_key=uuid4().hex
    )


async def test_live_edges_and_budget_of_queries(db, settings):
    container, conn = db
    engine = container.engine
    await conn.execute(
        text(
            "UPDATE catalog_stats SET published_at=NULL,checked_at=NULL,products=NULL,suppliers=NULL,offers=NULL,per_supplier=NULL,started_at=NULL"
        )
    )
    book, other = await _book(conn), await _book(conn)
    ids = sorted([await _item(conn) for _ in range(51)])
    for key in ids[:-1]:
        await _offer(conn, book, key, 99)
    catalog = container.catalog

    async def find(page=1, multi=False):
        return await catalog.search(
            "", book[0], None, None, page, 50, multi_supplier=multi, clamp=True
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(settings)), base_url="http://testserver"
    ) as client:
        response = await client.get("/", params={"supplier": book[0]})
        assert (
            html.fromstring(response.content.decode()).xpath("//dd[@data-counter]/text()")
            == ["—"] * 3
        )
        assert (await client.get("/catalog/stats")).json()["products"] is None
        assert await stats.publish(engine, 60) == "published"
        initial = await catalog.header()
        assert (await find())["total"] == 50
        oid = UUID(await _offer(conn, book, ids[-1], 210))
        await _offer(conn, other, ids[-1], 300)
        await _offer(conn, other, ids[-1], 302)
        assert await stats.publish(engine, 60) == "early"
        assert await catalog.header() == initial
        assert (await find(multi=True))["total"] == 1
        await conn.execute(
            update(versions).where(versions.c.offer_id == oid).values(price_with_vat=120)
        )
        first = await find()
        second = await find(2)
        assert [x["id"] for x in first["items"] + second["items"]] == ids
        assert await find() == first
        assert second["items"][0]["price_from"] == 120
        assert second["items"][0]["supplier_count"] == 2
        # После перезапуска процесс не знает границ и читает тот же готовый снимок.
        assert await create_app(settings).state.container.catalog.header() == initial
        statements = []

        def record(c, cursor, stmt, *_):
            if stmt.lower().lstrip().startswith(("select", "with")):
                statements.append(stmt.lower())

        event.listen(conn.sync_connection, "before_cursor_execute", record)
        try:
            for page in [1, 2, 1, 2, 1]:
                statements.clear()
                response = await client.get("/", params={"p": page, "supplier": book[0]})
                assert response.status_code == 200
                assert len(statements) <= 9
                assert all(
                    not any(
                        bad in sql
                        for bad in (
                            "lag(",
                            "jsonb_object_agg",
                            "catalog_members",
                            "array_agg(",
                            "count(",
                        )
                    )
                    for sql in statements
                )
                if page == 2:
                    assert any("catalog_live.name, catalog_live.id) >" in sql for sql in statements)
            statements.clear()
            data = (await client.get("/catalog/stats")).json()
            assert len(statements) == 1 and "catalog_stats" in statements[0]
            assert data["products"] == initial["products"] and "per_supplier" not in data
        finally:
            event.remove(conn.sync_connection, "before_cursor_execute", record)

        await conn.execute(
            update(offers).where(offers.c.id == oid).values(is_available_in_source=False)
        )
        assert not (await find(multi=True))["items"]
        assert (await find(2))["page"] == 1
        assert not (
            await client.get("/api/v1/products", params={"supplier": book[0], "page": 2})
        ).json()["items"]
        page = await client.get("/", params={"supplier": book[0], "p": 2})
        assert "1–50 из 50" in page.text and "Следующая страница" not in page.text
        assert await stats.publish(engine, 0) == "published"
        current = await catalog.header()
        assert current["offers"] == initial["offers"] + 2
        assert current["products"] == initial["products"] + 1
        assert current["suppliers"] == initial["suppliers"] + 1
        assert (await catalog.offer_counts())[other[0]] == 2
        assert await stats.publish(engine, 0) == "unchanged"


async def test_move_archive_restore_and_shared(db):
    c, conn = db
    a, b = await _book(conn), await _book(conn)
    x, y = await _item(conn), await _item(conn)
    await _offer(conn, a, x, 100)
    oid = UUID(await _offer(conn, b, y, 210))

    async def both():
        return (await c.catalog.search("", a[0], None, None, 1, 50, multi_supplier=True))["total"]

    before = await c.catalog.totals()
    assert await both() == 0
    await conn.execute(update(offers).where(offers.c.id == oid).values(product_id=x))
    assert await both() == 1
    assert (await c.catalog.totals())["products"] == before["products"] - 1
    for table, key in [(suppliers, b[0]), (products, x)]:
        await conn.execute(update(table).where(table.c.id == key).values(archived_at=func.now()))
        assert await both() == 0
        await conn.execute(update(table).where(table.c.id == key).values(archived_at=None))
        assert await both() == 1
    await conn.execute(update(offers).where(offers.c.id == oid).values(product_id=y))
    assert await both() == 0 and await c.catalog.totals() == before


async def test_revision_during_calculation_and_error(db, monkeypatch):
    c, conn = db
    book = await _book(conn)
    original = stats.exact
    revision = text("SELECT revision FROM catalog_cache_revision")
    await _offer(conn, book, await _item(conn), 120)
    prior = await conn.scalar(revision)

    async def concurrent(connection):
        row = await original(connection)
        await _offer(conn, book, await _item(conn), 150)
        return row

    monkeypatch.setattr(stats, "exact", concurrent)
    assert await stats.publish(c.engine, 0) == "published"
    assert await conn.scalar(text("SELECT revision FROM catalog_stats")) == prior
    assert await conn.scalar(revision) > prior
    previous = await c.catalog.header()

    async def failure(connection):
        await connection.execute(text("select 1/0"))

    monkeypatch.setattr(stats, "exact", failure)
    assert await stats.publish(c.engine, 0) == "failed"
    assert await c.catalog.header() == previous
    await conn.execute(text("UPDATE catalog_stats SET checked_at=now()-interval '121 seconds'"))
    assert (await c.catalog.header())["stale"]
    monkeypatch.setattr(stats, "exact", original)
    before = await conn.scalar(revision)
    assert await stats.publish(c.engine, 0) == "published"
    assert (await c.catalog.header())["offers"] == previous["offers"] + 1
    assert await conn.scalar(revision) == before
    assert not (await c.catalog.header())["stale"]
    assert await stats.publish(c.engine, 60) == "early"
    assert 0 < await stats.remaining(c.engine, 60) < 61


async def test_text_visibility_by_source_and_card(db):
    c, conn = db
    a, b = await _book(conn), await _book(conn)
    x, y = await _item(conn), await _item(conn)
    tag = uuid4().hex
    await _offer(conn, a, x, 40, article=tag)
    await _offer(conn, b, x, 45)
    await _offer(conn, b, y, 55, article=tag)
    await conn.execute(
        update(suppliers).where(suppliers.c.id == a[0]).values(archived_at=func.now())
    )
    await conn.execute(update(products).where(products.c.id == y).values(archived_at=func.now()))
    assert not (await c.catalog.search(tag, None, None, None, 1, 50))["items"]
    await conn.execute(update(products).where(products.c.id == y).values(archived_at=None))
    result = await c.catalog.search(tag, None, None, None, 1, 50)
    assert [r["id"] for r in result["items"]] == [y]


async def test_two_workers_and_reader_during_long_calculation(db, monkeypatch):
    """Два реальных соединения с тестовой БД. Долгий расчёт не закрывает чтение."""
    _, conn = db
    engine = conn.engine
    await stats.publish(engine, 0)
    async with engine.begin() as writer:
        await writer.execute(text("UPDATE catalog_stats SET generation=-1, started_at=NULL"))
    observed = asyncio.Event()
    release = asyncio.Event()
    exact = stats.exact

    async def delayed(connection):
        row = await exact(connection)
        observed.set()
        await asyncio.wait_for(release.wait(), 10)
        return row

    monkeypatch.setattr(stats, "exact", delayed)
    task = asyncio.create_task(stats.publish(engine, 1))
    try:
        await asyncio.wait_for(observed.wait(), 5)
        await asyncio.sleep(1.05)
        assert await asyncio.wait_for(stats.publish(engine, 1), 2) == "busy"
        async with engine.begin() as other:
            visible = await asyncio.wait_for(stats.snapshot(other, 1), 2)
            assert visible["published_at"] is not None
            await other.execute(text("UPDATE catalog_generation SET generation=generation+1"))
    finally:
        release.set()
        assert await task == "published"
    async with engine.connect() as reader:
        assert await reader.scalar(
            text(
                "SELECT s.generation < g.generation FROM catalog_stats s CROSS JOIN catalog_generation g"
            )
        )
    assert await stats.publish(engine, 1) == "published"
    assert await stats.publish(engine, 1) == "early"
