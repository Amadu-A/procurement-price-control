# tests/test_petrovich_acceptance.py
"""Приёмка в отдельной БД, Chromium и Qdrant. Выход к поставщику исключён."""

import asyncio
import json
import os
from collections import defaultdict
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import unquote, urlsplit
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import aio_pika
import httpx
import pytest
from openpyxl import load_workbook
from sqlalchemy import insert, select, update

from app.infrastructure.database import jobs as queue
from app.infrastructure.database.schema import jobs, offers, sources, versions
from app.infrastructure.sources import petrovich as p
from app.infrastructure.sources.browser import BrowserPublication
from app.workers.imports import process
from scripts import petrovich_archive
from tests.test_petrovich_postgres import Embedding
from tests.test_postgres import flow, ok  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.getenv("PPC_TEST_PETROVICH_UI") != "1" or not os.getenv("PPC_TEST_POSTGRES_PORT"),
    reason="Нужны отдельные тестовые PostgreSQL, Grid и Qdrant",
)
REPORT = Path(".tmp/reports/petrovich-production")
ARTICLE = "DE-442.01"
TITLE = "Адаптер Testbrand " + ARTICLE
CODE = "00120304"
UNIT = "шт."


@pytest.fixture
async def isolated(flow, monkeypatch):  # noqa: F811
    client, c = flow
    assert c.settings.postgres_host == "127.0.0.1"
    assert c.settings.postgres_db.startswith("procurement_quality_")
    await c.terms.initialize()
    port = int(os.environ["PPC_TEST_QDRANT_PORT"])
    c.vectors.url = f"http://127.0.0.1:{port}"
    c.vectors.alias = "test_petrovich_" + uuid4().hex
    REPORT.mkdir(parents=True, exist_ok=True)
    send = httpx.AsyncClient.send

    async def send_local(self, request, *args, **kwargs):
        if self is client:
            assert request.url.host == "testserver"
        elif request.url.host != "127.0.0.1" or request.url.port != port:
            raise httpx.ConnectError("Внешние сервисы отключены на стенде", request=request)
        return await send(self, request, *args, **kwargs)

    @asynccontextmanager
    async def tabs(*args, **kwargs):
        yield [SimpleNamespace(url=p.MOSCOW, is_closed=lambda: False)]

    monkeypatch.setattr(httpx.AsyncClient, "send", send_local)
    monkeypatch.setattr(p, "tabs", tabs)
    return client, c


async def operator_click(client, sid):
    """Браузер работает с настоящим ASGI-приложением через авторизованную тестовую сессию."""
    from playwright.sync_api import expect

    grid = os.environ["PPC_TEST_GRID_URL"]
    assert urlsplit(grid).hostname == "127.0.0.1"
    path = f"/api/v1/sources/{sid}/refresh"
    assert (await client.post(path, headers={"X-CSRF-Token": "invalid"})).status_code == 403
    loop = asyncio.get_running_loop()
    ids = []

    async def double_click(token):
        assert token
        clicks = await asyncio.gather(
            *(client.post(path, headers={"X-CSRF-Token": token}) for _ in range(2))
        )
        ids.extend(UUID(ok(result, 202)["id"]) for result in clicks)
        assert ids[0] == ids[1]
        return clicks[0]

    def run():
        def serve(route):
            request = route.request
            parts = urlsplit(request.url)
            assert parts.hostname == "testserver"
            if request.method == "POST":
                assert parts.path == path and not ids
                call = double_click(request.headers.get("x-csrf-token"))
            else:
                assert request.method == "GET"
                call = client.get(parts.path, params=parts.query)
            res = asyncio.run_coroutine_threadsafe(call, loop).result(15)
            route.fulfill(
                status=res.status_code,
                headers={
                    k: v
                    for k, v in res.headers.items()
                    if k in {"content-type", "content-security-policy", "cache-control", "etag"}
                },
                body=res.content,
            )

        with BrowserPublication(grid).browser(60) as browser:
            page = browser.new_page(viewport={"width": 1420, "height": 980})
            page.route("**/*", serve)
            page.goto(f"http://testserver/suppliers?q=Петрович#listing-{sid}")
            section = page.locator(f'[data-listing="{sid}"]')
            expect(section).to_contain_text("Ожидает первого запуска")
            expect(section.get_by_text("Продолжить обход")).to_have_count(0)
            button = section.get_by_role("button", name="Обновить каталог")
            expect(button).to_be_enabled()
            button.click()
            expect(section.get_by_text("Остановить обход")).to_be_visible(timeout=15000)
            page.reload()
            expect(section).to_have_attribute("data-active-job", str(ids[0]))
            page.screenshot(path=REPORT / "test-supplier-queued.png", full_page=True)

    await asyncio.to_thread(run)
    return ids[0]


@asynccontextmanager
async def delivery(c, ident):
    """К рабочим очередям доступа нет. Брокер сам назначает имя и удаляет временную очередь."""
    if not os.getenv("PPC_TEST_AMQP_URL"):
        bus = asyncio.Queue()

        async def send(job_id, kind):
            assert job_id == ident
            await bus.put(
                SimpleNamespace(
                    body=str(job_id).encode("ascii"), process=lambda **kw: nullcontext()
                )
            )

        await c.jobs.dispatch(send)
        assert bus.qsize() == 1
        yield bus.get_nowait()
        return

    url = urlsplit(os.environ["PPC_TEST_AMQP_URL"])
    if (
        url.scheme not in {"amqp", "amqps"}
        or not url.hostname
        or not url.password
        or unquote(url.username or "") != c.settings.rabbitmq_user
        or unquote(url.path.lstrip("/")) != c.settings.rabbitmq_vhost
    ):
        raise ValueError("Нужен проектный пользователь и vhost для временной очереди")
    connection = await aio_pika.connect(
        host=url.hostname,
        port=url.port or c.settings.rabbitmq_port,
        ssl=url.scheme == "amqps",
        virtualhost=c.settings.rabbitmq_vhost,
        login=c.settings.rabbitmq_user,
        password=unquote(url.password),
        timeout=8,
    )
    async with connection:
        channel = await connection.channel()
        test = await channel.declare_queue("", exclusive=True, auto_delete=True, timeout=8)
        sent = []

        async def publish(job_id, kind):
            assert job_id == ident and not sent
            await channel.default_exchange.publish(
                aio_pika.Message(str(job_id).encode("ascii"), message_id=str(job_id)),
                routing_key=test.name,
                mandatory=True,
                timeout=8,
            )
            sent.append(job_id)

        await c.jobs.dispatch(publish)
        assert sent == [ident]
        message = await test.get(timeout=8)
        assert message.message_id == str(ident)
        yield message


async def deliver(c, ident, status="succeeded"):
    """Из PostgreSQL outbox передаём сообщение настоящему обработчику worker."""
    async with asyncio.TaskGroup() as tasks:
        async with delivery(c, ident) as message:
            await process(c, message, tasks)
    async with c.engine.connect() as db:
        job = (await db.execute(select(jobs).where(jobs.c.id == ident))).one()
    assert job.status == status, (job.status, job.error, job.progress)
    return job.progress


class Models(Embedding):
    async def identity(self):
        return dict(size=2, model="test", preparation="test", probe=[1.0, 0.0])


async def index(c, ids, monkeypatch):
    """Очередь изменений переживает сбой upsert. Сверяем ID и отпечатки в активной коллекции."""
    v = c.vectors
    c.indexing.models = Models()
    target = v.alias + "_initial"
    await v.ensure(target, await c.indexing.models.identity())
    await v.switch(v.alias, target)

    async def sync(status="succeeded"):
        task = await c.spec_jobs.create("scheduler", "product_index", {"mode": "sync"}, None, "")
        return await deliver(c, task, status)

    async def broken(*args, **kwargs):
        raise ValueError("Контрольный сбой Qdrant")

    before = await c.spec_catalog.changes(len(ids) + 1)
    assert {str(pid) for pid, _ in before} == ids
    with monkeypatch.context() as patch:
        patch.setattr(v, "upsert", broken)
        await sync("failed")
    assert await c.spec_catalog.changes(len(ids) + 1) == before
    result = await sync()
    assert not await c.spec_catalog.changes(1)
    assert result["embedded"] == result["indexed"] == len(ids)
    assert (await sync()).get("embedded", 0) == 0
    assert await v.alias_target(v.alias) == target
    cards = await c.spec_catalog.cards(sorted(ids))
    assert await v.fingerprints(target, sorted(ids)) == {
        pid: card["fingerprint"] for pid, card in cards.items()
    }
    return result["indexed"]


async def verify_price(client, c, sid, row, monkeypatch):
    """Проверяем поиск и экспорт актуальной розницы с единицей и ссылкой при выключенном web."""
    pid = str(row.product_id)
    for query in (CODE, TITLE):
        items = ok(await client.get("/api/v1/products", params={"source": str(sid), "q": query}))[
            "items"
        ]
        assert [item["id"] for item in items] == [pid]
        (shown,) = items[0]["display_prices"]
        assert Decimal(shown["amount"]) == 1125 and shown["unit"] == UNIT
    (offer,) = ok(await client.get(f"/api/v1/products/{pid}/offers"))
    assert Decimal(offer["terms_retail_price"]) == Decimal(offer["terms_listed_price"]) == 1125
    assert offer["product_url"] == row.product_url and offer["terms_price_unit"] == UNIT
    assert offer["price_region"] == "Москва" and len(offer["prices"]) == 1
    assert offer["terms_source_type"] == "price_list"
    assert not offer["terms_wholesale_price"]
    headers = {"X-API-Key": c.settings.onec_api_key.get_secret_value()}
    src = dict(Caption=TITLE, Brand="Testbrand", Article=ARTICLE, Quantity="2", Units=UNIT)
    doc = {"file_name": "спецификация.xlsx", "items": [{"source": src}]}
    api = "/api/v1/specification-pricing"
    response = ok(await client.post(api + "/import-json", json=doc, headers=headers), 202)
    await deliver(c, UUID(response["job_id"]))
    path = f"{api}/{response['job_id']}"
    result = ok(
        await client.get(path + "/result.json?version=automatic&view=onec", headers=headers)
    )
    price = result["items"][0]["pricing"]
    assert price["product_id"] == pid and price["offer_id"] == str(row.id), price
    assert price["source_url"] == row.product_url and price["supplier_unit"] == UNIT
    assert price["source_type"] == "price_list" and not price["web_offer_url"]
    assert price["price_type"] == "retail" and price["contract_price"] is None
    assert price["is_estimated"] and not price["order_allowed"]
    assert Decimal(price["source_unit_price"]) == row.retail_price
    assert Decimal(price["purchase_price"]) == Decimal(price["retail_price"]) == row.retail_price
    assert Decimal(price["total"]) == row.retail_price * 2
    assert [entry["offer_id"] for entry in price["offers"]] == [str(row.id)]
    assert not price["web_offers"]
    review = ok(await client.get(path + "/review", headers=headers))
    (view,) = review["rows"]
    assert view["selected_source"] == "local" and not view["web_choices"]
    recheck = AsyncMock(side_effect=AssertionError("Повторный запрос к сайту при утверждении"))
    monkeypatch.setattr(c.spec_review.online, "recheck", recheck)
    approved = ok(
        await client.post(path + "/approve", headers=headers, json={"revision": review["revision"]})
    )
    assert approved["status"] == "approved"
    recheck.assert_not_awaited()
    final = ok(await client.get(path + "/result.json?version=approved&view=onec", headers=headers))
    chosen = final["items"][0]["pricing"]
    for key in (
        "offer_id",
        "offer_version_id",
        "source_type",
        "source_url",
        "retail_price",
        "total",
    ):
        assert chosen[key] == price[key]
    response = await client.get(path + "/result.xlsx", headers=headers)
    assert response.status_code == 200
    book = load_workbook(BytesIO(response.content))
    try:
        assert book.active["I2"].value == book.active["K2"].value == row.retail_price
        assert book.active["L2"].value == row.retail_price * 2
        assert book.active["AD2"].value == UNIT
        assert book.active["AB2"].hyperlink.target == row.product_url
        assert book.active["AC2"].hyperlink.target == price["product_card_url"]
    finally:
        book.close()


async def stored(c, sid):
    async with c.engine.connect() as db:
        rows = await db.execute(
            select(
                offers,
                versions.c.retail_price,
                versions.c.listed_price,
                versions.c.wholesale_price,
                versions.c.source_terms,
                versions.c.price_unit,
                versions.c.price_quantity,
                versions.c.currency,
            )
            .join(versions, offers.c.current_version_id == versions.c.id)
            .where(offers.c.source_id == sid)
        )
        return {r.source_item_key: r for r in rows}


async def test_full_registry_ui_worker(isolated, monkeypatch):
    client, c = isolated
    meta, cats = p.registry()
    assert len(cats) == 2775
    assert not await c.listings.configured(p.KEY)
    profile = p.profile(meta)
    sid = await c.listings.register(p.KEY, "СТД «Петрович»", p.SITE, profile)
    # Состояние до перехода на новый профиль, включая просроченный слот.
    legacy = uuid4()
    saturday = datetime(2026, 12, 26, 0, 5, tzinfo=ZoneInfo("Europe/Moscow"))
    async with c.engine.begin() as db:
        await db.execute(
            insert(jobs).values(
                id=legacy,
                kind="refresh",
                source_id=sid,
                status="failed",
                actor="scheduler",
                progress={"http_status": 403, "pages": 0},
                error="HTTP 403",
                parameters={"listing": True},
            )
        )
        await db.execute(
            update(sources)
            .where(sources.c.id == sid)
            .values(next_refresh_at=saturday, refresh_interval_hours=168)
        )
    with monkeypatch.context() as patch:
        patch.setattr(queue, "now", lambda: saturday + timedelta(minutes=1))
        assert not await c.jobs.schedule_due()
    assert sid == await c.listings.register(p.KEY, "СТД «Петрович»", p.SITE, profile)
    assert (await c.catalog.get_source(sid))["next_refresh_at"] is None
    assert (await c.jobs.get(legacy))["error"] == "HTTP 403"
    assert await c.listings.latest(sid) is None

    leaves = [p.moscow_category(cat) for cat in cats if not cat.parent]
    missed = leaves[-1]
    visited = []
    interrupted = True
    product = dict(
        code=CODE,
        name=TITLE,
        url=p.MOSCOW + f"product/{CODE}/",
        retail="1125.00",
        unit_label="За штуку",
        unit=UNIT,
        price_quantity="1",
        availability=True,
        param=[
            dict(name="Бренд", value="Testbrand"),
            dict(name="Артикул производителя", value=ARTICLE),
        ],
    )

    class Clock(datetime):
        # 2 775 виртуальных ожиданий по 34 с дают обход продолжительнее суток.
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(seconds=34 * len(visited))

    async def open_page(self, page, category, number, target, previous):
        assert number == 1 and target == category.url and target.startswith(p.MOSCOW)
        page.url = target
        visited.append(category.external_id)
        if category == missed and interrupted:
            raise p.SourceFormatError("Контрольная ошибка последней категории")
        if category in (leaves[0], leaves[1]):
            return "products", None, [product.copy()]
        if category == missed:
            return (
                "products",
                None,
                [
                    dict(
                        product,
                        code="002",
                        url=p.MOSCOW + "product/002/",
                        name="Труба профильная 70x30",
                        retail=None,
                        param=[dict(name="Материал", value="Сталь")],
                    )
                ],
            )
        return ("children" if category.parent else "empty"), None, []

    monkeypatch.setattr(p, "datetime", Clock)
    monkeypatch.setattr(p, "Crawl", petrovich_archive.Crawl)
    monkeypatch.setattr(p.Crawl, "open", open_page)
    ident = await operator_click(client, sid)
    path = f"/api/v1/jobs/{ident}/listing"
    ok(await client.post(path + "/cancel"), 202)
    await c.jobs.recover()
    assert (await c.jobs.get(ident))["status"] == "cancelled"
    assert not await c.jobs.schedule_due()
    # При отмене до первой страницы продолжать нечего. Нужен свежий снимок.
    assert (await client.post(path + "/resume")).status_code == 409
    previous = ident
    ident = UUID(ok(await client.post(f"/api/v1/sources/{sid}/refresh"), 202)["id"])
    assert ident != previous
    path = f"/api/v1/jobs/{ident}/listing"
    first = await deliver(c, ident)
    assert first["incomplete"] and first["failed_categories"] == 1
    assert len(cats) - 1 == first["completed"] and first["duplicates"] == 1
    assert first["elapsed_seconds"] >= 86400
    assert visited == [cat.external_id for cat in cats]
    assert (await c.catalog.get_source(sid))["next_refresh_at"] is None
    initial = await stored(c, sid)
    assert set(initial) == {CODE}
    interrupted = False
    retry = UUID(ok(await client.post(path + "/resume"), 202)["id"])
    assert retry != ident
    assert UUID(ok(await client.post(path + "/resume"), 202)["id"]) == retry
    final = await deliver(c, retry)
    assert final["completed"] == len(cats) and not final["incomplete"]
    assert len(visited) == len(cats) + 1 and visited[-1] == missed.external_id
    rows = await stored(c, sid)
    assert set(rows) == {CODE, "002"}
    assert rows[CODE].id == initial[CODE].id
    assert rows[CODE].current_version_id == initial[CODE].current_version_id
    assert rows["002"].retail_price is rows["002"].listed_price is None
    assert rows[CODE].retail_price == rows[CODE].listed_price == 1125
    assert rows[CODE].wholesale_price is None
    assert rows[CODE].mpn_raw == ARTICLE
    assert rows[CODE].price_quantity == 1 and rows[CODE].currency == "RUB"
    assert not {"conditional_tariff", "additional_prices"} & rows[CODE].source_terms.keys()
    active = await c.catalog.get_source(sid)
    slot = active["next_refresh_at"]
    assert active["config"]["listing_activated"] and slot > datetime.now(UTC)
    assert slot.astimezone(ZoneInfo("Europe/Moscow")).strftime("%w %H:%M") == "6 00:05"
    ids = {str(row.product_id) for row in rows.values()}
    assert len(ids) == 2
    count = await index(c, ids, monkeypatch)
    await verify_price(client, c, sid, rows[CODE], monkeypatch)
    assert (await c.listings.latest(sid))["id"] == retry
    assert len(visited) == len(cats) + 1
    with monkeypatch.context() as patch:
        patch.setattr(queue, "now", lambda: slot - timedelta(seconds=1))
        assert not await c.jobs.schedule_due()
        patch.setattr(queue, "now", lambda: slot)
        assert sorted(await asyncio.gather(c.jobs.schedule_due(), c.jobs.schedule_due())) == [0, 1]
        next_job = await c.listings.latest(sid)
        assert next_job["id"] != retry and next_job["status"] == "queued"
        assert (await c.catalog.get_source(sid))["next_refresh_at"] == slot + timedelta(days=7)
        ok(await client.post(f"/api/v1/jobs/{next_job['id']}/listing/cancel"), 202)
    result = dict(
        registry=meta["sha256"],
        first=first,
        after_resume=final,
        queue="AMQP exclusive" if os.getenv("PPC_TEST_AMQP_URL") else "asyncio.Queue",
        visited=len(visited),
        verified_ids=sorted(ids),
        qdrant_count=count,
        onec=dict(price="1125.00", quantity=2, total="2250.00", unit=UNIT),
        excel_price="1125.00",
        next_slot=slot.isoformat(),
    )
    (REPORT / "simulation.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )


@pytest.mark.skipif(
    not os.getenv("PPC_TEST_PETROVICH_SAMPLE"), reason="Нет выгрузки контрольных разделов"
)
async def test_observed_sample(isolated, monkeypatch):
    """Публикуем только уже полученные данные. Сетевой клиент не используется."""
    _, c = isolated
    path = Path(os.environ["PPC_TEST_PETROVICH_SAMPLE"]).resolve()
    assert path.is_relative_to(Path(".tmp").resolve())
    items = json.loads(path.read_text(encoding="utf-8"))
    assert items
    codes = defaultdict(list)
    groups = defaultdict(list)
    for item in items:
        assert item["category"] in {"12106", "12104", "94777250", "245635348"}
        assert item["region"] == "Москва" and item["url"].startswith(p.MOSCOW)
        groups[item["category"]].append(item)
        codes[item["code"]].append(item)
    _, registry = p.registry()
    cats = [cat for cat in registry if cat.external_id in groups]
    assert len(cats) == len(groups)
    meta = dict(sha256="isolated", categories=len(cats), complete=False)
    monkeypatch.setattr(p, "registry", lambda: (meta, cats))
    key = "sample" + uuid4().hex[:8]
    profile = dict(p.profile(meta), adapter=key, code=key)
    monkeypatch.setitem(c.import_price.listings, key, c.import_price.listings[p.KEY])
    sid = await c.listings.register(key, "Контроль " + key, f"https://{key}.example/", profile)

    async def replay(self, pages, categories, checkpoints):
        for source in categories:
            cat = p.moscow_category(source)
            records = groups[cat.external_id]
            mark = dict(
                number=1,
                state="products",
                url=cat.url,
                observed_at=records[0]["observed_at"],
                codes=[r["code"] for r in records],
                next=None,
            )
            checkpoints[cat.external_id] = []
            await self.save(cat.external_id, mark, records)

    monkeypatch.setattr(p, "Crawl", petrovich_archive.Crawl)
    monkeypatch.setattr(p.Crawl, "run", replay)
    ident = await c.jobs.enqueue(sid, "operator")
    result = await deliver(c, ident)
    rows = await stored(c, sid)
    assert rows.keys() == codes.keys()
    summary = {}
    for code, row in rows.items():
        item = p.consolidate(codes[code])
        retail = Decimal(item["retail"]) if item["retail"] else None
        assert row.listed_price == row.retail_price == retail and row.wholesale_price is None
        assert not {"conditional_tariff", "additional_prices"} & row.source_terms.keys()
        assert row.price_unit == item["unit"] and row.original_name == item["name"]
        assert row.last_seen_at == datetime.fromisoformat(item["observed_at"])
        assert row.product_url == item["url"]
        summary[code] = dict(
            name=row.original_name,
            unit=row.price_unit,
            retail_price=item["retail"],
            url=row.product_url,
            product_id=str(row.product_id),
            offer_id=str(row.id),
            observed_at=row.last_seen_at.isoformat(),
        )
    ids = {str(row.product_id) for row in rows.values()}
    count = await index(c, ids, monkeypatch)
    report = dict(job=result, qdrant_count=count, verified_ids=sorted(ids), offers=summary)
    (REPORT / "sample-postgres.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
