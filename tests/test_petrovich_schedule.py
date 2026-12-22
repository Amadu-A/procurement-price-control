# tests/test_petrovich_schedule.py
"""Первый проход, совместимость задания и календарь каталога без запросов к магазину."""

import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import insert, select, text, update

from app.domain.source_schedule import (
    activates_weekly,
    current_listing,
    expired_checkpoint,
    listing_parameters,
    next_check,
)
from app.infrastructure.database import jobs as queue
from app.infrastructure.database.listings import Listings
from app.infrastructure.database.schema import (
    jobs,
    listing_pages,
    operations,
    outbox,
    sources,
    suppliers,
)
from app.infrastructure.sources import petrovich as p
from app.presentation import web
from app.presentation.web import templates
from tests.test_postgres import flow  # noqa: F401

META = {"sha256": "registry", "categories": 2, "complete": False}
SLOT = datetime(2026, 12, 25, 21, 5, tzinfo=UTC)
WEEK = timedelta(days=7)


def source():
    profile = p.profile(META)
    assert profile["config"]["parser_version"] == p.VERSION
    assert not profile["refresh_interval_hours"]
    profile["config"]["listing_activated"] = False
    return dict(profile, revision=3, id=uuid4())


def full():
    return dict(
        registry=META,
        incomplete=False,
        failed_categories=0,
        categories=2,
        completed=2,
        product_rows=1,
        price_list_id=str(uuid4()),
    )


def test_first_publication_requires_operator_and_all_categories():
    src = source()
    manual = dict(actor="operator", parameters=listing_parameters(src))
    assert current_listing(src, manual)
    assert activates_weekly(src, manual, full())
    assert not activates_weekly(src, dict(manual, actor="test"), full())
    for missing in (
        dict(failed_categories=1),
        dict(completed=1),
        dict(categories=1, completed=1),
        dict(incomplete=True),
        dict(product_rows=0),
        dict(price_list_id=None),
        dict(registry={}),
    ):
        assert not activates_weekly(src, manual, {**full(), **missing})
    auto = dict(manual, actor="scheduler")
    assert not current_listing(src, auto)
    src["config"]["listing_activated"] = True
    assert current_listing(src, auto)
    assert not activates_weekly(src, manual, full())


def test_incompatible_listing_and_first_future_moscow_slot():
    src = source()
    params = listing_parameters(src)
    for stale in (
        dict(retry_revision=2),
        dict(parser_version="outdated"),
        dict(price_region="Другой регион"),
        dict(registry_sha256="other"),
    ):
        assert not current_listing(src, dict(actor="operator", parameters={**params, **stale}))
    active = dict(src, refresh_interval_hours=168)
    assert next_check(active, SLOT - timedelta(seconds=1), "UTC") == SLOT
    assert next_check(active, SLOT, "UTC") == SLOT + WEEK
    assert next_check(active, SLOT + WEEK + timedelta(days=3), "UTC") == SLOT + 2 * WEEK


def test_checkpoint_expiry_uses_observation_time_and_timezone():
    stamp = (SLOT - WEEK).isoformat()
    assert expired_checkpoint({"observed_at": stamp}, SLOT)
    assert not expired_checkpoint({"observed_at": stamp}, SLOT - timedelta(seconds=1))
    for unknown in ({}, {"observed_at": "ошибка"}, {"observed_at": "2026-12-23"}):
        assert expired_checkpoint(unknown, SLOT)


def test_operator_actions_and_progress_survive_page_reload():
    src = dict(source(), last_error="HTTP 403")
    owner = dict(id=uuid4(), name="СТД «Петрович»", offer_count=0, files=[], agreement_count=0)

    def render(last, operator=True):
        return templates.env.get_template("suppliers.html").render(
            rows=[owner], connections={owner["id"]: [dict(src, latest_job=last)]}, operator=operator
        )

    waiting = render(None)
    assert waiting.count("Обновить каталог") == 1 and "Ожидает первого запуска" in waiting
    assert "После первой полной загрузки — по субботам в 00:05 МСК" in waiting
    assert "Следующий запуск" not in waiting and "Продолжить обход" not in waiting
    assert "Обновить каталог" not in render(None, operator=False)
    assert "в контрольном реестре" in waiting and "Начать сбор всех разделов" not in waiting
    held = render(
        dict(
            id=uuid4(),
            status="failed",
            started_at=SLOT,
            updated_at=SLOT,
            access_denied_before_catalog=True,
            progress=dict(http_status=403, network=dict(access_hold=1)),
        )
    )
    assert "пауза после отказа HTTP 403" in held and "Повторного обращения" in held
    archived = dict(
        created_at=SLOT,
        job_id=uuid4(),
        action="price_import",
        result="failed",
        listing=True,
        details=dict(error="HTTP 403", pages=0),
        next_refresh_at=None,
    )
    journal = templates.env.get_template("journal.html").render(rows=[archived])
    assert "HTTP 403" not in waiting and "HTTP 403" in journal
    assert str(archived["job_id"]) in journal
    src.update(last_error=None)
    last = dict(
        id=uuid4(),
        status="running",
        started_at=SLOT,
        updated_at=SLOT + timedelta(hours=30),
        progress=dict(
            stage="Сбор страниц каталога",
            current_category="123",
            current_page=4,
            completed=1,
            categories=2,
            retail_prices=24,
            missing_prices=5,
            estimated_seconds_left=65,
        ),
    )
    running = render(last)
    assert str(last["id"]) in running and "Остановить обход" in running
    assert "26.12.2026 00:05" in running and "27.12.2026 06:05" in running
    assert "Категорий пройдено 1 из 2" in running and "Обновить каталог" not in running
    assert "Осталось примерно <span>2</span> мин" in running
    assert "Продолжить обход" not in render(dict(last, status="cancelled"))
    last["can_resume"] = True
    last["progress"]["pages"] = 3
    assert "Продолжить обход" in render(dict(last, status="cancelled"))
    last["progress"].update(incomplete=True, price_list_id=str(uuid4()), index_changes=5)
    published = render(dict(last, status="succeeded"))
    assert "Продолжить обход" in published and "принята частично" in published
    assert "передано в очередь 5" in published


async def test_catalog_has_one_entry_point_and_keeps_manual_price_lists(monkeypatch):
    owner, supplier = dict(id=uuid4()), dict(id=uuid4())
    managed = dict(supplier_id=owner["id"], parser=p.KEY)
    ordinary = dict(supplier_id=supplier["id"], parser=None)
    catalog = SimpleNamespace(
        supplier_choices=AsyncMock(return_value=[owner, supplier]),
        source_choices=AsyncMock(return_value=[managed, ordinary]),
        job_list=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(web, "c", lambda _: SimpleNamespace(catalog=catalog))
    monkeypatch.setattr(web, "page", lambda *_, **data: data)
    req = SimpleNamespace(session={"operator": True})
    screen = await web.prices(req)
    assert screen["suppliers"] == [supplier] and screen["sources"] == [ordinary]
    extra = dict(supplier_id=owner["id"], parser=None)
    catalog.source_choices.return_value = [managed, ordinary, extra]
    screen = await web.prices(req)
    assert screen["suppliers"] == [owner, supplier] and screen["sources"] == [ordinary, extra]


class LocalTransaction:
    """Репозитории используют одно тестовое соединение с временными таблицами."""

    def __init__(self, connection):
        self.connection = connection

    @asynccontextmanager
    async def begin(self):
        async with self.connection.begin_nested():
            yield self.connection

    connect = begin


@pytest.mark.skipif(not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная PostgreSQL")
async def test_old_schedule_first_partial_resume_and_missed_week(flow, monkeypatch):  # noqa: F811
    _, container = flow
    moment = SLOT
    monkeypatch.setattr(queue, "now", lambda: moment)
    monkeypatch.setattr("app.infrastructure.database.listings.now", lambda: moment)
    async with container.engine.begin() as conn:
        # Отдельный сеанс не видит заданий и расписаний других сценариев приёмки.
        for table in (suppliers, sources, jobs, operations, outbox, listing_pages):
            await conn.execute(
                text(
                    f"CREATE TEMP TABLE {table.name} (LIKE public.{table.name} INCLUDING ALL) ON COMMIT DROP"
                )
            )
        await conn.execute(
            text(
                "ALTER TABLE processing_jobs ALTER COLUMN created_at SET DEFAULT clock_timestamp()"
            )
        )
        repo = queue.JobRepository(LocalTransaction(conn), 300, 300, "UTC")
        store = Listings(repo)
        profile = p.profile(META)

        async def register():
            return await store.register(p.KEY, "СТД «Петрович»", p.SITE, profile)

        async def state():
            return (await conn.execute(select(sources))).mappings().one()

        sid = await register()
        old_config = {**profile["config"]}
        old_config.pop("parser_version")
        await conn.execute(
            update(sources).values(
                config=old_config,
                refresh_interval_hours=168,
                next_refresh_at=SLOT,
                last_error="HTTP 403",
            )
        )
        refused = uuid4()
        legacy = dict(
            source_id=sid,
            kind="refresh",
            actor="operator",
            parameters={"listing": True, "retry_revision": 1},
        )
        await conn.execute(
            insert(jobs).values(**legacy, id=refused, status="failed", error="HTTP 403")
        )
        assert await repo.schedule_due() == 0
        expired = uuid4()
        await conn.execute(
            insert(jobs).values(
                **legacy, id=expired, status="running", lease_until=datetime.now(UTC) - WEEK
            )
        )
        await repo.recover()
        assert (await repo.get(expired))["status"] == "failed"
        obsolete = uuid4()
        await conn.execute(insert(jobs).values(**legacy, id=obsolete, status="queued"))
        assert await repo.claim(obsolete) is None
        assert (await repo.get(obsolete))["status"] == "failed"
        stale_plan = uuid4()
        await conn.execute(
            insert(jobs).values(**dict(legacy, actor="scheduler"), id=stale_plan, status="queued")
        )
        assert await register() == sid
        assert (await repo.get(stale_plan))["status"] == "failed"
        assert (await state())["next_refresh_at"] is None and await store.latest(sid) is None
        assert (await repo.get(refused))["error"] == "HTTP 403"
        await queue.log(
            conn,
            "price_import",
            "operator",
            "failed",
            source_id=sid,
            job_id=refused,
            details={"error": "HTTP 403", "pages": 0},
        )
        monkeypatch.setattr(container.catalog, "engine", repo.engine)
        assert await container.catalog.job_list() == []
        assert (await container.catalog.journal())[0]["details"]["error"] == "HTTP 403"
        with pytest.raises(queue.Conflict):
            await store.control(refused, "operator", True)
        with pytest.raises(queue.Conflict):
            await repo.enqueue(sid, "operator", bootstrap=True)
        with pytest.raises(queue.Conflict):
            await repo.enqueue(sid, "operator", idempotency_key="spec-1")
        # До загрузки первого раздела не было данных для продолжения.
        denied = await repo.enqueue(sid, "operator")
        failed, _ = await repo.claim(denied)
        failure = p.Stop("HTTP 403 · xhr · POST moscow.petrovich.ru/__qrator/validate", 403)
        await store.blocked(failed, failure, {"403": 1})
        last = await store.latest(sid)
        assert not last["can_resume"] and last["access_denied_before_catalog"]
        assert last["progress"]["retry_after_kind"] == "absent"
        assert last["progress"]["retry_at"] is None
        assert last["progress"]["supplier_retry_at"] is None
        assert not (await state())["config"]["listing_activated"]
        with pytest.raises(queue.Conflict, match="пригодных страниц"):
            await store.control(denied, "operator", True)
        await repo.recover()
        assert (await repo.get(denied))["status"] == "failed"
        # Историческая синтетическая секунда не является подтверждением срока от сайта.
        legacy_progress = dict(
            blocked=True,
            http_status=403,
            pages=0,
            retry_at=(moment + timedelta(seconds=1)).isoformat(),
        )
        await conn.execute(update(jobs).where(jobs.c.id == denied).values(progress=legacy_progress))
        legacy_job = await store.latest(sid)
        assert legacy_job["access_denied_before_catalog"] and not legacy_job["can_resume"]
        assert not legacy_job["progress"].get("supplier_retry_at")
        moment += WEEK
        assert await repo.schedule_due() == 0
        ident = await repo.enqueue(sid, "operator")
        assert await register() == sid and await repo.enqueue(sid, "operator") == ident
        assert (await container.catalog.job_list())[0]["id"] == ident
        job, _ = await repo.claim(ident)
        changed = dict(profile, config=dict(profile["config"], parser_version="future"))
        with pytest.raises(queue.Conflict):
            await store.register(p.KEY, "СТД «Петрович»", p.SITE, changed)
        assert (await store.latest(sid))["status"] == "running"
        observed = moment.isoformat()
        await store.save(
            job, "A", dict(state="products", number=1, next=None, observed_at=observed), [], {}
        )
        await store.save(
            job,
            "B",
            dict(state="products", number=1, next="button", observed_at=SLOT.isoformat()),
            [],
            {},
        )
        await store.save(
            job, "B", dict(state="products", number=2, next=None, observed_at=observed), [], {}
        )
        with pytest.raises(queue.Conflict):
            await store.checkpoints(dict(job, lease_token=uuid4()))
        assert list(await store.checkpoints(job)) == ["A"]
        assert list(await conn.scalars(select(listing_pages.c.category))) == ["A"]
        await store.save(job, "B", dict(state="error", number=1, observed_at=observed), [], {})
        async with repo.engine.begin() as tx:
            await repo.finish(
                tx, job, summary=dict(full(), incomplete=True, completed=1, failed_categories=1)
            )
        partial = await state()
        assert (
            partial["last_error"]
            and not partial["next_refresh_at"]
            and not partial["last_checked_at"]
        )
        assert partial["last_attempt_at"] and await repo.schedule_due() == 0
        assert (await store.latest(sid))["can_resume"]
        moment += WEEK
        assert not (await store.latest(sid))["can_resume"]
        with pytest.raises(queue.Conflict, match="пригодных страниц"):
            await store.control(ident, "operator", True)
        moment -= WEEK
        resumed = await store.control(ident, "operator", True)
        assert await store.control(ident, "operator", True) == resumed
        assert ident != resumed
        job, _ = await repo.claim(resumed)
        assert list(await store.checkpoints(job)) == ["A"]
        async with repo.engine.begin() as tx:
            await repo.finish(tx, job, summary=full())
        assert await register() == sid
        active = await state()
        assert (
            active["config"]["listing_activated"]
            and active["last_checked_at"]
            and not active["last_error"]
        )
        assert active["next_refresh_at"] == SLOT + 2 * WEEK and not await repo.schedule_due()
        manual = await repo.enqueue(sid, "operator")
        job, _ = await repo.claim(manual)
        moment += WEEK
        assert not await repo.schedule_due()
        async with repo.engine.begin() as tx:
            await repo.finish(tx, job, summary=full())
        assert await repo.schedule_due() == 1 and await repo.schedule_due() == 0
        assert (await state())["next_refresh_at"] == SLOT + 3 * WEEK
        planned = (await store.latest(sid))["id"]
        assert planned != manual
        moment += WEEK
        await store.control(planned, "operator", False)
        await repo.recover()
        assert not await repo.schedule_due() and not await repo.claim(planned)
        assert (await state())["next_refresh_at"] == SLOT + 4 * WEEK
