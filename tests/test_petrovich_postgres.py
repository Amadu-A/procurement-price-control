# tests/test_petrovich_postgres.py
"""Загрузка снимков в отдельные PostgreSQL и Qdrant без обращения к поставщику."""

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select, update

from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.schema import (
    index_changes,
    jobs,
    listing_pages,
    observations,
    offers,
    operations,
    price_lists,
    sources,
    versions,
)
from app.infrastructure.sources import petrovich as p
from app.workers.imports import cleanup_listings, run_listing
from scripts import petrovich_archive
from tests.test_petrovich import CAT, parsed
from tests.test_postgres import consume, create_supplier, flow, ok, upload  # noqa: F401

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная PostgreSQL"
)


class Embedding:
    """Изолированный детерминированный вектор для проверки поиска в настоящей коллекции."""

    async def embed(self, texts):
        return [[1.0, 0.0] if "Труба профильная" in s else [0.0, 1.0] for s in texts]


async def index(container, ids):
    name = "test_" + uuid4().hex
    vectors = container.vectors
    port = int(os.environ["PPC_TEST_QDRANT_PORT"])
    vectors.url = f"http://127.0.0.1:{port}"
    container.indexing.models = Embedding()
    await vectors.ensure(name, dict(size=2, model="test", preparation="test", probe=[1.0, 0.0]))
    await vectors.switch(name + "_active", name)
    assert await container.indexing.batch(name, ids, 2) == 2
    assert await container.indexing.batch(name, ids, 2) == 0
    results = await vectors.search(name, [[1.0, 0.0], [0.0, 1.0]], 1)
    assert [r[0][0] for r in results] == ids
    return name


async def reconcile(container, target, rows, expected):
    """Сверяем все UUID снимка, включая карточки других поставщиков, и поисковые отпечатки."""
    ids = sorted({str(row.product_id) for row in rows.values()})
    assert await container.indexing.batch(target, ids, 2) == expected
    assert await container.vectors.alias_target(target + "_active") == target
    cards = await container.spec_catalog.cards(ids)
    assert set(cards) == set(ids)
    assert await container.vectors.fingerprints(target, ids) == {
        pid: card["fingerprint"] for pid, card in cards.items()
    }
    print("Сверка ID каталога и Qdrant", ids, "изменено точек", expected)


async def scheduled(c, sid):
    async with c.engine.begin() as conn:
        await conn.execute(
            update(sources)
            .where(sources.c.id == sid)
            .values(next_refresh_at=datetime.now(UTC) - timedelta(days=2))
        )
    ticks = await asyncio.gather(c.jobs.schedule_due(), c.jobs.schedule_due())
    assert sorted(ticks) == [0, 1] and await c.jobs.schedule_due() == 0
    queued = await c.listings.latest(sid)
    assert queued["status"] == "queued"
    return queued["id"]


async def restart(c, job, mark, monkeypatch):
    ident = job["id"]
    token = job["lease_token"]
    assert await c.listings.active_lease(ident, token)
    assert not await c.listings.orphaned(ident, token)
    assert not await c.listings.orphaned(uuid4(), token)
    async with c.listings.exclusive(job) as pulse:
        await pulse()
        with pytest.raises(Conflict):
            async with c.listings.exclusive(job):
                pytest.fail("Второй обход не должен начинаться")
    await c.listings.save(job, "2", dict(number=1, state="error", error="Сбой страницы"), [], {})
    async with c.engine.begin() as conn:
        await conn.execute(
            update(jobs)
            .where(jobs.c.id == ident)
            .values(lease_until=datetime.now(UTC) - timedelta(seconds=5))
        )
    with pytest.raises(Conflict):
        await c.listings.heartbeat(job)
    with pytest.raises(Conflict):
        await c.listings.save(job, CAT.external_id, {"number": 2}, [], {})
    await c.jobs.recover()
    assert (await c.jobs.get(ident))["status"] == "queued"
    assert await c.listings.checkpoints(job) == {CAT.external_id: [mark]}
    current, _ = await c.jobs.claim(ident)
    assert await c.listings.orphaned(ident, token)
    assert not await c.listings.orphaned(ident, current["lease_token"])
    assert not await c.listings.active_lease(ident, token)
    async with c.listings.exclusive(current):
        await c.listings.heartbeat(current)
    adapter = c.listing_adapters[p.KEY]
    monkeypatch.setattr(adapter, "cleanup", AsyncMock())
    stale = c.storage.staging(ident).with_suffix(f".{token}.jsonl")
    active = c.storage.staging(ident).with_suffix(f".{current['lease_token']}.jsonl")
    other = c.storage.staging(uuid4()).with_suffix(f".{token}.jsonl")
    for path in (stale, active, other):
        path.write_text("{}", encoding="utf-8")
    await cleanup_listings(c)
    assert not stale.exists() and active.exists() and other.exists()
    adapter.cleanup.assert_awaited_once()
    active.unlink()
    other.unlink()
    return current


async def test_import_restart_schedule(flow, xlsx, monkeypatch):  # noqa: F811
    client, c = flow
    c.import_store.publisher.batch_size = 2
    tag = "T" + uuid4().hex[:8].upper()
    _, other = await create_supplier(client, "Контроль " + tag)
    book = xlsx(
        [
            ["ЕНС", "Наименование", "Артикул", "Бренд", "Производитель", "Цена с НДС", "Ед. изм."],
            ["001", "Клапан " + tag, tag + "B", tag, tag, 200, "шт."],
        ]
    )
    assert (await consume(c, ok(await upload(client, other["id"], book), 202)["id"]))[
        "status"
    ] == "succeeded"

    async def state(source):
        async with c.engine.connect() as conn:
            return {
                r.source_item_key: r
                for r in await conn.execute(
                    select(offers, versions.c.retail_price)
                    .join(versions, versions.c.id == offers.c.current_version_id)
                    .where(offers.c.source_id == source)
                )
            }

    foreign = (await state(UUID(other["id"])))["001"]
    cats = [CAT, p.Category("2", "Подборка", p.MOSCOW + "catalog/2/", ("Подборка",))]
    meta = dict(sha256="unit", categories=2, complete=False)
    monkeypatch.setattr(p, "registry", lambda: (meta, cats))
    profile = p.profile(meta)
    sid = await c.listings.register(p.KEY, "СТД «Петрович»", p.SITE, profile)
    assert sid == await c.listings.register(p.KEY, "СТД «Петрович»", p.SITE, profile)
    html = (await client.get("/suppliers", params=dict(q="Петрович"))).text
    assert "Петрович · каталог сайта" in html and "Обновить каталог" in html
    assert "Ожидает первого запуска" in html and "Обновление цен не подключено" not in html
    assert await c.listings.latest(sid) is None
    assert not await c.jobs.schedule_due()
    url = f"/api/v1/sources/{sid}/refresh"
    # Развёртывание исключает ручной старт на другом соединении. При обрыве
    # транзакции остаётся только штатная проверка источника.
    async with c.engine.begin() as deploy:
        await deploy.scalar(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtextextended("procurement:listing:deployment:petrovich", 0)
                )
            )
        )
        assert (await client.post(url)).status_code == 409
        assert await c.listings.latest(sid) is None
    clicks = await asyncio.gather(client.post(url), client.post(url))
    ident = UUID(ok(clicks[0], 202)["id"])
    assert ident == UUID(ok(clicks[1], 202)["id"])
    claimed, other_claim = await asyncio.gather(c.jobs.claim(ident), c.jobs.claim(ident))
    assert bool(claimed) != bool(other_claim)
    job, source = claimed or other_claim
    assert source["id"] == sid and source["next_refresh_at"] is None
    assert not source["config"]["listing_activated"]
    mark = dict(number=1, state="products", url=CAT.url, codes=["603758"], next=None)

    def product(code, name=None):
        data = parsed()
        data.update(
            category="12106",
            category_url=CAT.url,
            page=1,
            category_path=["Трубы"],
            observed_at=datetime.now(UTC).isoformat(),
        )
        if name:
            data.update(
                name=name,
                code=code,
                url=p.MOSCOW + f"product/{code}/",
                param=[
                    dict(name="Бренд", value=tag),
                    dict(name="Производитель", value=tag),
                    dict(name="Артикул", value=tag + "B"),
                ],
            )
        return data

    progress = dict(
        stage="Сбор страниц каталога",
        pages=1,
        categories=2,
        completed=1,
        unique_codes=1,
        current_category=CAT.external_id,
        current_page=1,
        current_url=CAT.url,
        elapsed_seconds=27750,
        network={"bytes": 5056},
    )
    first_pipe = product("603758")
    mark["observed_at"] = first_pipe["observed_at"]
    await c.listings.save(job, CAT.external_id, mark, [first_pipe], progress)
    active = ok(await client.get("/api/v1/operations"))[0]
    assert active["job_id"] == str(ident) and active["details"]["current_url"] == CAT.url
    html = (await client.get("/journal")).text
    assert "Категорий пройдено 1 из 2" in html and "7:42:30" in html
    assert "5056 байт" in html and CAT.url in html
    job = await restart(c, job, mark, monkeypatch)
    base = f"/api/v1/jobs/{ident}"
    ok(await client.post(base + "/listing/cancel"), 202)
    assert ok(await client.get(base))["status"] == "cancelled"
    assert await c.listings.orphaned(ident, job["lease_token"])
    assert (await c.listings.latest(sid))["can_resume"]
    async with c.engine.begin() as deploy:
        await deploy.scalar(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtextextended("procurement:listing:deployment:petrovich", 0)
                )
            )
        )
        assert (await client.post(base + "/listing/resume")).status_code == 409
    ok(await client.post(base + "/listing/resume"), 202)
    assert ok(await client.post(base + "/listing/resume"), 202)["id"] == str(ident)
    assert (await c.listings.checkpoints(job))["12106"] == [mark]

    cycle = 1
    visited = []

    @asynccontextmanager
    async def tabs(*args, **kwargs):
        yield [type("Tab", (), {"url": CAT.url})()]

    async def open_page(self, page, category, *args):
        if cycle == 6 and category.external_id != CAT.external_id:
            raise p.Stop("Ограничение частоты", 429, temporary=False, retry_after=3600)
        visited.append(category.external_id)
        page.url = category.url
        if category.external_id == CAT.external_id:
            if cycle == 4:
                raise p.SourceFormatError("Ошибка разметки")
            return "products", None, [dict(product("603758"), retail="535.00")]
        batch = [
            product("0001", "Клапан " + tag),
            dict(product("603758"), retail="518.00" if cycle == 1 else "535.00"),
            dict(
                product("603758"),
                code="0002",
                name="Исполнение А" if cycle == 1 else "Исполнение Б",
            ),
        ]
        if cycle > 1:
            batch.append(dict(product("603758"), code="0003", name="Другой товар"))
        if cycle == 4:
            batch.pop(1)
        if cycle == 5:
            batch[0].update(
                name="Заменённый насос",
                param=[
                    {"name": "Артикул производителя", "value": tag + "Z"},
                    {"name": "Бренд", "value": tag + "NEW"},
                ],
            )
            batch[-1].update(retail=None, availability=False)
        return "products", None, batch

    monkeypatch.setattr(p, "tabs", tabs)
    monkeypatch.setattr(p, "Crawl", petrovich_archive.Crawl)
    monkeypatch.setattr(p.Crawl, "open", open_page)

    async def run(ident):
        result = await consume(c, str(ident))
        assert result["status"] == "succeeded", result
        return result["progress"], await state(sid)

    first, before = await run(ident)
    activated = await c.catalog.get_source(sid)
    assert activated["config"]["listing_activated"] and activated["refresh_interval_hours"] == 168
    next_slot = activated["next_refresh_at"]
    assert next_slot > datetime.now(UTC)
    assert next_slot.astimezone(ZoneInfo("Europe/Moscow")).strftime("%w %H:%M") == "6 00:05"
    assert sid == await c.listings.register(p.KEY, "СТД «Петрович»", p.SITE, profile)
    assert (await c.catalog.get_source(sid))["next_refresh_at"] == next_slot
    assert "Новых предложений · 3" in (await client.get("/journal")).text
    assert visited == ["2"]
    assert (
        first["duplicates"] == 1 and first["new_offers"] == 3 and first["price_discrepancies"] == 1
    )
    assert before["0001"].product_id == foreign.product_id
    assert before["603758"].retail_price == 518
    print(
        "Единая тестовая карточка",
        foreign.product_id,
        "предложения Петровича и другого поставщика",
        before["0001"].id,
        foreign.id,
    )
    async with c.engine.connect() as conn:
        details = await conn.scalar(
            select(operations.c.details).where(
                operations.c.source_id == sid, operations.c.action == "listing_discrepancy"
            )
        )
        conflict = details["amounts"]["603758"]
        assert conflict["selected"] == "518.00"
        assert conflict["category_url"] == cats[1].url and conflict["observed_at"]
        assert conflict["page"] == 1 and conflict["unit"] == "шт." and conflict["quantity"] == "1"
        assert len(conflict["observations"]["retail"]) == 2
    ids = [str(before["603758"].product_id), str(foreign.product_id)]
    if os.getenv("PPC_TEST_QDRANT_PORT"):
        target = await index(c, ids)
        await reconcile(c, target, before, 1)

    async def marks():
        async with c.engine.connect() as conn:
            return dict(
                (
                    await conn.execute(
                        select(index_changes.c.product_id, index_changes.c.changed_at).where(
                            index_changes.c.product_id.in_([UUID(v) for v in ids])
                        )
                    )
                )
                .tuples()
                .all()
            )

    previous_marks = await marks()
    assert len(previous_marks) == 2
    cycle = 2
    second_id = await scheduled(c, sid)
    assert second_id != ident
    second, after = await run(second_id)
    assert visited == ["2", "12106", "2"] and second["next_refresh_at"]
    assert second["new_offers"] == 1 and second["new_versions"] == 2
    assert before["0001"].current_version_id == after["0001"].current_version_id
    assert after["603758"].id == before["603758"].id
    assert after["603758"].product_id == before["603758"].product_id
    assert after["603758"].retail_price == 535 and after["0002"].original_name == "Исполнение Б"
    if os.getenv("PPC_TEST_QDRANT_PORT"):
        assert await c.indexing.batch(target, ids, 2) == 0
        await reconcile(c, target, after, 2)

    assert await marks() == previous_marks
    planner = c.identity.plan

    async def prohibited(*args):
        pytest.fail("Повторное сопоставление неизменившихся описаний")

    monkeypatch.setattr(c.identity, "plan", prohibited)
    cycle = 3
    third, again = await run(await c.jobs.enqueue(sid, "operator"))
    assert third["new_versions"] == third["changed_items"] == 0 and len(again) == 4
    assert third["index_changes"] == 0
    if os.getenv("PPC_TEST_QDRANT_PORT"):
        await reconcile(c, target, again, 0)
    cycle = 4
    partial, final = await run(await c.jobs.enqueue(sid, "operator"))
    assert partial["incomplete"] and partial["failed_categories"] == 1
    assert final["603758"].is_available_in_source and final["603758"].retail_price == 535
    assert (await state(UUID(other["id"])))["001"] == foreign
    async with c.engine.connect() as conn:
        assert (
            await conn.scalar(
                select(func.count())
                .select_from(listing_pages)
                .where(listing_pages.c.job_id == ident)
            )
            == 0
        )
        assert (
            await conn.scalar(
                select(func.count())
                .select_from(price_lists)
                .where(price_lists.c.source_id == sid, price_lists.c.path.is_not(None))
            )
            == 2
        )
        assert (
            await conn.scalar(
                select(func.count())
                .select_from(operations)
                .where(operations.c.source_id == sid, operations.c.action == "listing_discrepancy")
            )
            == 1
        )
        assert (
            await conn.scalar(
                select(func.count())
                .select_from(observations)
                .where(observations.c.offer_id == final["603758"].id)
            )
            == 3
        )
    monkeypatch.setattr(c.identity, "plan", planner)
    cycle = 5
    changed, rebound = await run(await c.jobs.enqueue(sid, "operator"))
    assert changed["reassigned_offers"] == 1
    assert (
        rebound["0001"].id == before["0001"].id and rebound["0001"].product_id != foreign.product_id
    )
    assert (await state(UUID(other["id"])))["001"] == foreign
    assert not rebound["0003"].is_available_in_source
    assert (await marks())[foreign.product_id] > previous_marks[foreign.product_id]
    async with c.engine.connect() as conn:
        assert await conn.scalar(
            select(index_changes.c.changed_at).where(
                index_changes.c.product_id == rebound["0001"].product_id
            )
        )
    cycle = 6
    failed_id = await c.jobs.enqueue(sid, "operator")
    failed, active = await c.jobs.claim(failed_id)
    await run_listing(c, failed, active)
    status = await c.jobs.get(failed_id)
    assert status["status"] == "failed" and status["progress"]["http_status"] == 429
    assert status["progress"]["next_refresh_at"]
    assert status["progress"]["retry_after_kind"] == "seconds"
    assert status["progress"]["retry_at"] == status["progress"]["supplier_retry_at"]
    assert (await client.post(url)).status_code == 409
    assert (await c.listings.latest(sid))["id"] == failed_id
    assert (await c.listings.latest(sid))["can_resume"]
    assert not (await c.listings.latest(sid))["access_denied_before_catalog"]
    async with c.engine.begin() as conn:
        await conn.execute(
            update(sources)
            .where(sources.c.id == sid)
            .values(next_refresh_at=datetime.now(UTC) - timedelta(minutes=2))
        )
    assert await c.jobs.schedule_due() == 0
    assert (await c.listings.latest(sid))["id"] == failed_id
    assert await state(sid) == rebound
    assert list(await c.listings.checkpoints(failed)) == ["12106"]
    assert (await c.catalog.get_source(sid))["connection_http_status"] == 429
    assert (await client.post(f"/api/v1/jobs/{failed_id}/listing/resume")).status_code == 409
    assert await c.jobs.schedule_due() == 0
    async with c.engine.begin() as conn:
        await conn.execute(
            update(jobs)
            .where(jobs.c.id == failed_id)
            .values(retry_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    assert ok(await client.post(f"/api/v1/jobs/{failed_id}/listing/resume"), 202)["id"] == str(
        failed_id
    )
    cycle = 5
    visited.clear()
    resumed, active = await c.jobs.claim(failed_id)
    await run_listing(c, resumed, active)
    assert visited == ["2"] and (await c.jobs.get(failed_id))["status"] == "succeeded"
    assert not await c.listings.checkpoints(resumed)
    print(
        "Снимки",
        [
            (
                r["unique_codes"],
                r["new_offers"],
                r["new_products"],
                r["new_versions"],
                r["changed_items"],
            )
            for r in (first, second, third, partial)
        ],
    )
