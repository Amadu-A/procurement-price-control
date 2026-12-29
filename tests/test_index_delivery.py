# tests/test_index_delivery.py
"""Версионный журнал полной сборки на изолированной PostgreSQL."""

import os
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, insert, select, update

from app.application.specification_name_matching import SearchUnavailable
from app.infrastructure.database.connection import database
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.schema import (
    index_builds,
    index_changes,
    index_journal,
    manufacturers,
    offers,
    products,
    sources,
    suppliers,
    versions,
)
from app.infrastructure.database.specification import SpecificationCatalog
from app.infrastructure.database.specification_jobs import SpecificationJobs
from tests.test_active_catalog import _add, _offer, _series
from tests.test_fiztech_postgres import db as db

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная PostgreSQL"
)


@pytest.fixture
async def catalog(db):
    c, conn = db
    # Внешняя транзакция db откатывается, включая данные соседних тестов.
    await conn.execute(delete(index_changes))
    await conn.execute(delete(index_journal))
    return c.spec_catalog


async def _product(conn, maker=None):
    return await _add(
        conn,
        products,
        name="Контрольный товар",
        identity_key=uuid4().hex,
        attributes={},
        manufacturer_id=maker,
    )


async def test_two_destinations_old_tail_replay_and_new_version(db, catalog):
    _, conn = db
    first = await _product(conn)
    old = await catalog.changes(10)
    build = uuid4()
    state = await catalog.start_build(build, "новый", "рабочий")
    assert state["pending"] == 1 and not state["published_at"]
    assert await catalog.changes(10, build) == old
    assert (await catalog.queue_status())["oldest_id"] == str(first)
    await catalog.acknowledge(old)
    assert not await catalog.changes(1)
    assert await catalog.dirty([first, str(uuid4())], build) == {str(first)}
    assert (await catalog.queue_status(build))["pending"] == 1

    # Повторные изменения между чтением и подтверждением. Даже при равных
    # метках времени старое подтверждение не снимает новую версию.
    await conn.execute(update(products).where(products.c.id == first).values(name="А"))
    before = await catalog.changes(1)
    await conn.execute(
        update(index_changes)
        .where(index_changes.c.product_id == first)
        .values(changed_at=index_changes.c.changed_at)
    )
    await catalog.acknowledge(before)
    await catalog.acknowledge(old, build)
    current = await catalog.changes(10)
    assert current != before and current == await catalog.changes(10, build)
    await catalog.acknowledge(current, build)
    assert await catalog.changes(10) == current
    assert not await catalog.dirty([first], build)
    await catalog.acknowledge(current)
    assert (await catalog.queue_status())["pending"] == 0
    assert (await catalog.queue_status(build))["pending"] == 0
    assert await catalog.start_build(build, "новый", "рабочий") == state
    # Даже после обеих доставок доступно воспроизведение после отката.
    older = uuid4()
    await catalog.start_build(older, "восстановленный", "новый")
    assert await catalog.changes(10, older) == current


async def test_insert_before_cursor_and_busy_product(db, catalog):
    _, conn = db
    generation = uuid4()
    await catalog.start_build(generation, "первый", None)
    late, hot, older = sorted(uuid4() for _ in range(3))

    async def add(key):
        await conn.execute(
            insert(products).values(id=key, identity_key=uuid4().hex, name="Вставка", attributes={})
        )

    await add(hot)
    await add(older)
    assert await catalog.page(str(UUID(int=older.int - 1)), 1) == [str(older)]
    await add(late)
    assert str(late) not in await catalog.page(str(older), 100)
    await conn.execute(update(products).where(products.c.id == hot).values(mpn="new"))
    assert (await catalog.changes(1))[0][0] == older
    assert (await catalog.changes(1, generation))[0][0] == older
    first = await catalog.changes(2, generation)
    assert [pid for pid, _ in first] == [older, late]
    await catalog.acknowledge(first, generation)
    assert set(dict(await catalog.changes(10, generation))) == {hot}
    assert set(dict(await catalog.changes(10))) == {older, late, hot}


async def test_offer_visibility_and_card_dependencies(db, catalog):
    _, conn = db
    maker = await _add(conn, manufacturers, name="Завод", normalized_name=uuid4().hex)
    pid, other = await _product(conn, maker), await _product(conn)
    seller = await _add(conn, suppliers, name="Поставщик", slug=uuid4().hex)
    series = await _series(conn, seller)
    oid = UUID(await _offer(conn, series, pid, 10, article="ABC"))
    other_version = await _add(
        conn,
        versions,
        offer_id=oid,
        listed_price=20,
        vat_mode="unknown",
        price_status="numeric",
        source_type="xlsx",
        value_hash=uuid4().hex,
    )
    await catalog.acknowledge(await catalog.changes(10))
    offer = update(offers).where(offers.c.id == oid)
    await conn.execute(offer.values(current_version_id=other_version))
    await conn.execute(
        update(versions).where(versions.c.id == other_version).values(listed_price=11)
    )
    assert not await catalog.changes(1)

    async def change(statement, *ids):
        await conn.execute(statement)
        pending = await catalog.changes(5)
        assert set(dict(pending)) == set(ids)
        await catalog.acknowledge(pending)

    async def articles():
        return (await catalog.cards([str(pid)]))[str(pid)]["articles"]

    assert await articles() == ["ABC"]
    for field in ("original_name", "supplier_article", "original_brand", "original_manufacturer"):
        await change(offer.values(**{field: "Изменение"}), pid)
    await change(offer.values(supplier_article="ABC"), pid)
    await change(
        update(products)
        .where(products.c.id == pid)
        .values(attributes={"characteristic_text": "Ду 40", "configuration_key": "код"}),
        pid,
    )
    assert (await catalog.cards([str(pid)]))[str(pid)]["characteristic_text"] == "Ду 40"
    await change(offer.values(current_version_id=None), pid)
    assert not await articles()
    await change(offer.values(current_version_id=other_version), pid)
    assert await articles() == ["ABC"]
    await change(offer.values(is_available_in_source=False), pid)
    assert not await articles()
    await change(offer.values(is_available_in_source=True), pid)
    await change(update(manufacturers).where(manufacturers.c.id == maker).values(name="Цех"), pid)
    assert (await catalog.cards([str(pid)]))[str(pid)]["manufacturer"] == "Цех"
    seller_update = update(suppliers).where(suppliers.c.id == seller)
    await change(seller_update.values(archived_at=func.now()), pid)
    assert not await articles()
    await change(seller_update.values(archived_at=None), pid)
    await change(seller_update.values(inn="7722753969", kpp="772301001"), pid)
    source = update(sources).where(sources.c.id == series[1])
    await change(source.values(code="vi-xlsx"), pid)
    assert not await articles()
    await change(source.values(code="again"), pid)
    assert await articles() == ["ABC"]
    await change(offer.values(product_id=other), pid, other)
    assert not await articles()
    product = update(products).where(products.c.id == pid)
    await change(product.values(archived_at=func.now()), pid)
    assert not await catalog.cards([str(pid)])
    await change(product.values(archived_at=None), pid)
    assert str(pid) in await catalog.cards([str(pid)])
    await change(delete(products).where(products.c.id == pid), pid)
    assert not await catalog.cards([str(pid)])


class Alias:
    target = "старый"
    calls = 0

    async def alias_target(self, alias):
        return self.target

    async def switch(self, alias, name, *, expected):
        assert self.target == expected
        self.calls += 1
        self.target = name
        raise TimeoutError


async def test_gap_between_qdrant_and_database(db, catalog):
    _, conn = db
    v, build = Alias(), uuid4()
    await catalog.start_build(build, "новый", "старый")
    pid = await _product(conn)
    assert not await catalog.publish_if_complete(v, "новый", "рабочий", build)
    assert not v.calls
    await catalog.acknowledge(await catalog.changes(10, build), build)
    v.target = "чужой"
    with pytest.raises(SearchUnavailable):
        await catalog.publish_if_complete(v, "новый", "рабочий", build)
    v.target = "старый"
    assert not await catalog.publish_if_complete(v, "новый", "рабочий", build)
    assert v.target == "новый" and v.calls == 1
    await conn.execute(update(products).where(products.c.id == pid).values(mpn="новый код"))
    assert await catalog.publish_if_complete(v, "новый", "рабочий", build)
    assert v.calls == 1
    state = await catalog.start_build(build, "новый", "новый")
    assert state["published_at"] and state["previous"] == "старый"
    assert await catalog.dirty([pid], build) == {str(pid)}
    assert set(dict(await catalog.changes(10))) == {pid}
    with pytest.raises(SearchUnavailable):
        await catalog.start_build(build, "вторая цель", "новый")


async def test_preexisting_transaction_and_writer_lock(settings):
    settings.postgres_port = int(os.environ["PPC_TEST_POSTGRES_PORT"])
    if test_db := os.getenv("PPC_TEST_POSTGRES_DB"):
        assert test_db.startswith("procurement_quality_")
        settings.postgres_db = test_db
    assert settings.postgres_host == "127.0.0.1" and settings.postgres_user == "procurement_quality"
    engine = database(settings)
    catalog = SpecificationCatalog(engine, None)
    generation, pid = uuid4(), uuid4()
    target = generation.hex
    try:
        async with catalog.index_writer():
            with pytest.raises(SearchUnavailable):
                async with catalog.index_writer():
                    pytest.fail("Повторный вход пишущего процесса")
            jobs = SpecificationJobs(SimpleNamespace(engine=engine))
            with pytest.raises(Conflict):
                await jobs.create("scheduler", "product_index", {"mode": "sync"}, None, "")
        async with catalog.index_writer():
            async with engine.begin() as writer:
                await writer.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                await writer.scalar(select(func.now()))
                await catalog.start_build(generation, target, "старый")
                await writer.execute(insert(index_changes).values(product_id=pid))
                assert not await catalog.dirty([pid], generation)
                assert not await catalog.publish_if_complete(Alias(), target, "рабочий", generation)
            assert await catalog.dirty([pid], generation) == {str(pid)}
    finally:
        async with engine.begin() as conn:
            await conn.execute(delete(index_changes).where(index_changes.c.product_id == pid))
            await conn.execute(delete(index_journal).where(index_journal.c.product_id == pid))
            await conn.execute(delete(index_builds).where(index_builds.c.job_id == generation))
        await engine.dispose()
