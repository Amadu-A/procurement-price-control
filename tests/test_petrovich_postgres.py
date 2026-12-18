# tests/test_petrovich_postgres.py
"""Загрузка снимков в отдельные PostgreSQL и Qdrant без обращения к поставщику."""

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update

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
from app.workers.imports import run_listing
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
    assert await container.indexing.batch(name, ids, 2) == 2
    assert await container.indexing.batch(name, ids, 2) == 0
    results = await vectors.search(name, [[1.0, 0.0], [0.0, 1.0]], 1)
    assert [r[0][0] for r in results] == ids
    return name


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
    cats = [CAT, p.Category("2", "Подборка", p.SITE + "catalog/2/", ("Подборка",))]
    meta = dict(sha256="unit", categories=2, complete=False)
    monkeypatch.setattr(p, "registry", lambda: (meta, cats))
    profile = p.profile(meta)
    sid = await c.listings.register(p.KEY, "СТД «Петрович»", p.SITE, profile)
    assert sid == await c.listings.register(p.KEY, "СТД «Петрович»", p.SITE, profile)
    html = (await client.get("/suppliers", params=dict(q="Петрович"))).text
    assert "Петрович · каталог сайта" in html and "Обновить каталог" in html
    assert "Обновление по расписанию" in html and "Обновление цен не подключено" not in html
    assert await c.listings.latest(sid) is None
    async with c.engine.begin() as conn:
        await conn.execute(
            update(sources)
            .where(sources.c.id == sid)
            .values(next_refresh_at=datetime.now(UTC) - timedelta(days=2))
        )
    assert await c.jobs.schedule_due() == 1 and await c.jobs.schedule_due() == 0
    queued = await c.listings.latest(sid)
    assert queued["status"] == "queued"
    url = f"/api/v1/sources/{sid}/refresh"
    ident = UUID(ok(await client.post(url), 202)["id"])
    assert ident == queued["id"]
    claimed, other_claim = await asyncio.gather(c.jobs.claim(ident), c.jobs.claim(ident))
    assert bool(claimed) != bool(other_claim)
    job, source = claimed or other_claim
    assert source["id"] == sid and source["next_refresh_at"] > datetime.now(UTC)
    await c.listings.heartbeat(job)
    async with c.engine.begin() as conn:
        await conn.execute(
            update(jobs)
            .where(jobs.c.id == ident)
            .values(lease_until=datetime.now(UTC) - timedelta(seconds=5))
        )
    await c.jobs.recover()
    assert (await c.jobs.get(ident))["status"] == "queued"
    job, _ = await c.jobs.claim(ident)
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
                url=p.SITE + f"product/{code}/",
                param=[
                    dict(name="Бренд", value=tag),
                    dict(name="Производитель", value=tag),
                    dict(name="Артикул", value=tag + "B"),
                ],
            )
        return data

    await c.listings.save(job, CAT.external_id, mark, [product("603758")], {"pages": 1})
    base = f"/api/v1/jobs/{ident}"
    ok(await client.post(base + "/listing/cancel"), 202)
    assert ok(await client.get(base))["status"] == "cancelled"
    ok(await client.post(base + "/listing/resume"), 202)
    assert (await c.listings.checkpoints(job))["12106"] == [mark]

    cycle = 1
    visited = []

    @asynccontextmanager
    async def tabs(*args):
        yield [type("Tab", (), {"url": CAT.url})() for _ in range(3)]

    async def open_page(self, page, category, *args):
        if cycle == 6:
            raise p.Stop("Ограничение частоты", 429, temporary=False, retry_after=3600)
        visited.append(category.external_id)
        page.url = category.url
        if category == CAT:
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
            batch[-1].update(retail=None, gold=None)
        return "products", None, batch

    monkeypatch.setattr(p, "tabs", tabs)
    monkeypatch.setattr(p.Crawl, "open", open_page)

    async def run(ident):
        result = await consume(c, str(ident))
        assert result["status"] == "succeeded", result
        return result["progress"], await state(sid)

    first, before = await run(ident)
    assert visited == ["2"]
    assert (
        first["duplicates"] == 1 and first["new_offers"] == 3 and first["price_discrepancies"] == 1
    )
    assert before["0001"].product_id == foreign.product_id
    assert before["603758"].retail_price == 518
    ids = [str(before["603758"].product_id), str(foreign.product_id)]
    if os.getenv("PPC_TEST_QDRANT_PORT"):
        target = await index(c, ids)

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
    second, after = await run(await c.jobs.enqueue(sid, "operator"))
    assert second["new_offers"] == 1 and second["new_versions"] == 2
    assert before["0001"].current_version_id == after["0001"].current_version_id
    assert after["603758"].id == before["603758"].id
    assert after["603758"].product_id == before["603758"].product_id
    assert after["603758"].retail_price == 535 and after["0002"].original_name == "Исполнение Б"
    if os.getenv("PPC_TEST_QDRANT_PORT"):
        assert await c.indexing.batch(target, ids, 2) == 0

    assert await marks() == previous_marks
    planner = c.identity.plan

    async def prohibited(*args):
        pytest.fail("Повторное сопоставление неизменившихся описаний")

    monkeypatch.setattr(c.identity, "plan", prohibited)
    cycle = 3
    third, again = await run(await c.jobs.enqueue(sid, "operator"))
    assert third["new_versions"] == third["changed_items"] == 0 and len(again) == 4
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
    assert (await c.catalog.get_source(sid))["connection_http_status"] == 429
    assert (await client.post(f"/api/v1/jobs/{failed_id}/listing/resume")).status_code == 409
    deferred = await c.jobs.enqueue(sid, "operator")
    assert await c.jobs.claim(deferred) is None
    await c.listings.control(deferred, "operator", False)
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
