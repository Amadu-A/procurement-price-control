# tests/test_vi_products.py
"""Поставка под заказ, курсор и повторяемое дополнение принятого каталога."""

import asyncio
import json
import os
import socket
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select, text, update
from test_postgres import consume, create_supplier, ok
from test_postgres import flow as flow
from test_vi_openapi import XML, archive, quoted

from app.application.source_ports import SourceAccessError
from app.application.vi_openapi import BASE, MOSCOW
from app.application.vi_products import distinct, read_product, same_listing
from app.domain.specification_prices import source_tariffs
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.schema import jobs, offers, sources, versions
from app.infrastructure.database.vi_rate import RequestWindow
from app.infrastructure.database.vi_sync import retry_delay

postgres = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Отдельная PostgreSQL"
)


async def drain_test_index(c):
    # В изолированной фикстуре общий планировщик индекса не запущен.
    async with c.engine.begin() as conn:
        await conn.execute(text("DELETE FROM product_index_changes"))
        await conn.execute(
            text("UPDATE vi_cycles SET next_try=now() WHERE stats->>'phase'='Индексация'")
        )


def test_fixed_vi_host_dns_retry_does_not_retry_access_denials():
    exc = SourceAccessError("Не удалось разрешить имя поставщика")
    exc.__cause__ = socket.gaierror(socket.EAI_NONAME, "DNS")
    assert [retry_delay(exc, n) for n in range(6)] == [5, 30, 120, 600, 1800, None]
    assert retry_delay(SourceAccessError("Непубличный адрес"), 0) is None
    assert retry_delay(SourceAccessError("Нет доступа", 403), 0) is None
    assert retry_delay(SourceAccessError("Ограничение", 429, retry_after=80), 1) == 80


def test_return_requires_same_page_and_brand():
    xml = dict(offer_id="109", sku="0001", vendor="Sample", vendorCode="AB-01")
    item = dict(
        sku="0001",
        brandName="Sample",
        productCode="AB-01",
        siteUrl="https://www.vseinstrumenti.ru/view_goods_by_id_redirect.php?id=109",
    )
    assert same_listing(xml, item, "0001")
    for different in [
        dict(offer_id="19"),
        dict(vendor="Other"),
        dict(vendorCode="AB-02"),
        dict(sku="1"),
    ]:
        assert not same_listing(xml | different, item, "0001")


@postgres
@pytest.mark.parametrize("legacy", [True, False])
async def test_return_preserves_store_and_time(flow, monkeypatch, legacy):  # noqa: F811
    client, c = flow
    _, saved = await create_supplier(client, "ВИ, возврат " + uuid4().hex)
    sid = UUID(saved["id"])
    async with c.engine.begin() as conn:
        await conn.execute(
            update(sources)
            .where(sources.c.id == sid)
            .values(
                kind="openapi",
                adapter="vi_openapi",
                url=BASE,
                enabled=True,
                config={"region_id": MOSCOW},
            )
        )
    c.vi.token = SecretStr(uuid4().hex)
    c.vi.window = None
    monkeypatch.setattr(c.vi, "throttle", lambda: None)
    xml = XML
    sku = "00107"
    item = quoted(45, 12) | dict(
        name="Tool for test 107",
        brandName="Test brand",
        productCode="VI-107",
        sku=sku,
        unit="Штука",
        siteUrl="https://www.vseinstrumenti.ru/view_goods_by_id_redirect.php?id=881",
    )
    c.vi.transport = lambda: httpx.MockTransport(
        lambda r: httpx.Response(200, content=archive(xml))
    )
    monkeypatch.setattr(
        c.vi,
        "search",
        lambda s, term, limit, offset, sort: {"products": [item] if term == "Parts" else []},
    )

    async def accept():
        reply = ok(await client.post(f"/api/v1/sources/{sid}/refresh"), 202)
        row = await consume(c, reply["id"])
        assert row["status"] == "succeeded", row.get("error")

    await accept()
    await c.vi_sync.command(sid, "start", boundary=1)
    await c.vi_sync.step()
    for _ in range(3):
        await c.vi_sync.step()
    async with c.engine.connect() as conn:
        oid, pid = (
            await conn.execute(
                select(offers.c.id, offers.c.product_id).where(
                    offers.c.source_id == sid, offers.c.sku == sku
                )
            )
        ).one()
    before = (await c.spec_catalog.commercial([pid]))[0][str(pid)]
    seen = next(o["quote_seen"] for o in before if o["offer_id"] == oid)
    xml = XML.replace(
        b"</offers>",
        b'<offer id="881"><sku>00107</sku><name>Tool for test 107</name><model>Model-107</model><vendor>Test brand</vendor><currencyId>RUR</currencyId><price>50</price></offer></offers>',
    )
    if legacy:
        monkeypatch.setattr("app.infrastructure.database.imports.same_listing", lambda *a: False)
    await accept()
    result = await c.offer_prices.reconcile_returned(sid)
    assert result["stock"] == int(legacy)
    assert (await c.offer_prices.reconcile_returned(sid))["linked"] == 0
    after = (await c.spec_catalog.commercial([pid]))[0][str(pid)]
    row = next(o for o in after if o["offer_id"] == oid)
    assert row["quote_seen"] == seen and row["listed_price"] == 50
    assert row["available_quantity"] == 12 and row["wholesale_price"] == 45
    await c.vi_sync.command(sid, "cancel")


def test_availability_and_deduplication():
    now = datetime.now(UTC)
    item = quoted(0, 0) | dict(sku="0002", deliveryDates={"pickup": "0001-01-01T00:00:00Z"})
    v, s = read_product(item, MOSCOW, now)
    assert v["sku"] == "0002" and s["status"] == "zero" and v["wholesale_price"] is None
    item.update(stock={})
    assert read_product(item, MOSCOW, now)[1]["status"] == "unknown"
    item.update(deliveryDates={"courier": (now + timedelta(days=3)).isoformat()})
    assert read_product(item, MOSCOW, now)[1]["status"] == "order"
    assert read_product(item, MOSCOW, now)[0]["available_quantity"] is None
    item.update(stock={"atWarehouse": 0})
    zero, state = read_product(item, MOSCOW, now)
    assert (
        state["status"] == "order"
        and zero["available_quantity"] == 0
        and state["effective_quantity"] is None
    )
    assert distinct([item, item]) == {"0002": item}
    assert distinct([item, item | dict(unit="пара")]) == {"0002": None}
    with pytest.raises(ValueError):
        read_product(item, "unknown", now)


@postgres
async def test_products_cycle(flow, monkeypatch):  # noqa: F811
    client, c = flow
    _, saved = await create_supplier(client, "Проверка ВИ " + uuid4().hex)
    sid = UUID(saved["id"])
    async with c.engine.begin() as conn:
        await conn.execute(
            update(sources)
            .where(sources.c.id == sid)
            .values(
                kind="openapi",
                adapter="vi_openapi",
                url=BASE,
                enabled=True,
                config={"region_id": MOSCOW},
            )
        )
    c.vi.token = SecretStr(uuid4().hex)
    c.vi.window = None
    monkeypatch.setattr(c.vi, "throttle", lambda: None)
    sync = c.vi_sync
    c.import_store.vi_sync_enabled = True
    c.settings.vi_products_sync_enabled = True
    url = f"/api/v1/sources/{sid}/refresh"
    more = b"".join(
        f'<offer id="{a}"><sku>{a}</sku><name>Test {a}</name><price>11</price></offer>'.encode()
        for a in range(300, 304)
    )
    xml = XML.replace(b"</offers>", more + b"</offers>")
    extra = "0081903"
    body = xml

    def serve(r):
        if body is None:
            assert r.headers["If-None-Match"] == '"rev"'
            return httpx.Response(304)
        return httpx.Response(200, content=archive(body), headers={"etag": '"rev"'})

    c.vi.transport = lambda: httpx.MockTransport(serve)
    stock = 5

    def search(source, term, limit, offset=0, sort="asc"):
        assert term == "Parts" or term == extra
        products = [extra, "0002"] if term == "Parts" else [term]
        return {
            "products": [
                quoted(77, stock)
                | dict(
                    sku=term,
                    name="Test " + term,
                    brandName="Fixture",
                    productCode="A-" + term,
                    unit="Штука",
                    deliveryDates={},
                )
                for term in products
            ]
        }

    monkeypatch.setattr(c.vi, "search", search)

    async def refresh():
        reply = ok(await client.post(url), 202)
        row = await consume(c, reply["id"])
        assert row["status"] == "succeeded", row["error"]
        assert row["progress"]["products_cycle"]
        return row

    async def check(k):
        async with c.engine.connect() as conn:
            return (
                (
                    await conn.execute(
                        select(offers, versions.c.wholesale_price, versions.c.listed_price)
                        .join(versions, offers.c.current_version_id == versions.c.id)
                        .where(offers.c.source_id == sid, offers.c.sku == k)
                    )
                )
                .mappings()
                .one()
            )

    async def run():
        for _ in range(10):
            await drain_test_index(c)
            await sync.step()
            data = await sync.command(sid, "status")
            if data["status"] == "succeeded":
                return data
        raise AssertionError(data)

    await refresh()
    await sync.command(sid, "start")
    await sync.step()
    got = await asyncio.gather(sync.claim(), sync.claim())
    assert sum(x is not None for x in got) == 1
    cycle, _, task = next(x for x in got if x)
    assert (await sync.command(sid, "pause"))["status"] == "pausing"
    await sync.finish_page(
        cycle,
        got[0][1] if got[0] else got[1][1],
        task,
        search(None, "Parts", 40)["products"],
        40,
        datetime.now(UTC),
    )
    assert not await sync.step()
    await sync.command(sid, "resume")
    assert (await run())["stats"]["created"] == 1
    before = await check(extra)
    assert before["wholesale_price"] == 77 and before["listed_price"] is None
    # Уточнение по кнопке использует тот же канал, не превращает дополнение в XML.
    quote_url = f"/api/v1/sources/{sid}/offers/{before['id']}/refresh-price"
    first_quote = await consume(c, ok(await client.post(quote_url), 202)["id"])
    assert first_quote["status"] == "succeeded" and first_quote["progress"]["new_versions"] == 0
    assert (await check(extra))["vi_state"]["status"] == "stock"
    old = await check("0002")
    body = xml.replace(
        b'<offer id="222"><sku>0002</sku><name>Second</name><price>12</price></offer>', b""
    )
    await refresh()
    lost = await check("0002")
    assert not lost["is_available_in_source"] and lost["vi_state"]["effective_quantity"] == "0"
    assert (await check(extra))["is_available_in_source"]
    with pytest.raises(Conflict):
        await c.offer_prices.sku(sid, old["id"])
    await run()
    after = await check("0002")
    assert (
        after["is_available_in_source"]
        and old["id"] == after["id"]
        and old["product_id"] == after["product_id"]
    )
    assert before["current_version_id"] == (await check(extra))["current_version_id"]
    # На срок плановой проверки 304 всё равно ставит новый цикл. Не потерять хвост.
    body = None
    prior = await sync.command(sid, "start")
    await sync.step()
    stale, stale_source, stale_task = await sync.claim()
    async with c.engine.begin() as conn:
        await conn.execute(
            update(sources)
            .where(sources.c.id == sid)
            .values(
                refresh_interval_hours=168, next_refresh_at=datetime.now(UTC) - timedelta(seconds=5)
            )
        )
    assert await c.jobs.schedule_due() >= 1
    async with c.engine.connect() as conn:
        job = await conn.scalar(
            select(jobs.c.id).where(jobs.c.actor == "scheduler", jobs.c.source_id == sid)
        )
    # При постановке расписания даём уже полученной странице зафиксироваться.
    await sync.finish_page(stale, stale_source, stale_task, [], 40, datetime.now(UTC))
    assert not await sync.claim()
    queued = await consume(c, str(job))
    assert queued["status"] == "succeeded" and queued["progress"]["products_cycle"] != str(
        prior["cycle"]
    )
    await sync.finish_page(
        stale, stale_source, stale_task, [quoted(1, 0) | dict(sku=extra)], 40, datetime.now(UTC)
    )
    assert (await check(extra))["is_available_in_source"]
    stock = 0
    await run()
    assert not (await check(extra))["is_available_in_source"]
    stock = 5
    body = xml.replace(b"11:15:00", b"11:16:00")
    await refresh()
    await sync.command(sid, "start")
    await run()
    new = await check("0002")
    assert new["id"] == old["id"] and new["listed_price"] == 12 and new["vi_state"] is None
    assert (await check(extra))["id"] == before["id"]
    await sync.command(sid, "start")
    await sync.step()
    cycle, source, task = await sync.claim()
    dns = SourceAccessError("Не удалось разрешить имя поставщика")
    dns.__cause__ = socket.gaierror(socket.EAI_NONAME, "DNS")
    await sync.fail(cycle, task, dns)
    assert (await sync.command(sid, "status"))["status"] == "running"
    assert not await sync.claim()
    async with c.engine.begin() as conn:
        await conn.execute(
            text("UPDATE vi_cycles SET next_try=now() WHERE id=:id"), dict(id=cycle["id"])
        )
    cycle, _, same = await sync.claim()
    assert (
        same["key"] == task["key"]
        and same["position"] == task["position"]
        and same["attempts"] == 1
    )
    await sync.fail(cycle, same, SourceAccessError("Отказ", 403))
    assert (await sync.command(sid, "status"))["status"] == "failed"
    # Смена календарной даты сама по себе больше не выключает товар.
    async with c.engine.begin() as conn:
        await conn.execute(
            text("UPDATE vi_queries SET checked_at=now()-interval '31 days' WHERE source_id=:sid"),
            dict(sid=sid),
        )
        await conn.execute(
            text(
                "UPDATE supplier_offers SET vi_legacy_until=now()-interval '12 days' WHERE id=:oid"
            ),
            dict(oid=before["id"]),
        )
    assert await c.offer_prices.sku(sid, before["id"])
    assert (await check(extra))["is_available_in_source"]
    c.import_store.vi_sync_enabled = False
    body = None
    reply = ok(await client.post(url), 202)
    assert "products_cycle" not in (await consume(c, reply["id"]))["progress"]


@postgres
@pytest.mark.skipif(not os.getenv("PPC_VI_SAMPLE"), reason="Контрольный ответ ВИ вне Git")
async def test_real_responses_offline(flow, monkeypatch):  # noqa: F811
    client, c = flow
    samples = json.loads(Path(os.environ["PPC_VI_SAMPLE"]).read_text(encoding="utf-8-sig"))
    data = {str(item["sku"]): item for item in samples}
    _, saved = await create_supplier(client, "Проверка ВИ " + uuid4().hex)
    sid = UUID(saved["id"])
    async with c.engine.begin() as conn:
        await conn.execute(
            update(sources)
            .where(sources.c.id == sid)
            .values(
                kind="openapi",
                adapter="vi_openapi",
                url=BASE,
                enabled=True,
                config={"region_id": MOSCOW},
            )
        )
    c.vi.token = SecretStr(uuid4().hex)
    c.vi.window = None
    monkeypatch.setattr(c.vi, "throttle", lambda: None)
    c.vi.transport = lambda: httpx.MockTransport(
        lambda r: httpx.Response(200, content=archive(XML))
    )
    reply = ok(await client.post(f"/api/v1/sources/{sid}/refresh"), 202)
    assert (await consume(c, reply["id"]))["status"] == "succeeded"
    monkeypatch.setattr(
        c.vi,
        "search",
        lambda s, term, limit, offset, sort: {
            "products": list(data.values())[offset : offset + limit] if term == "Parts" else []
        },
    )
    v = c.vectors
    v.url = os.environ["PPC_VI_QDRANT"]
    name = "test_vi_" + uuid4().hex
    await v.ensure(name, dict(size=2, model="test", preparation="test", probe=[1, 0]))
    try:
        for i in range(2):
            await c.vi_sync.command(sid, "start")
            for _ in range(len(data) + 50):
                await drain_test_index(c)
                await c.vi_sync.step()
                if (await c.vi_sync.command(sid, "status"))["status"] == "succeeded":
                    break
            report = await c.vi_sync.command(sid, "status")
            assert report["status"] == "succeeded"
            assert report["stats"].get("new_versions") == (0 if i else len(data)), report
            async with c.engine.connect() as conn:
                rows = (
                    (
                        await conn.execute(
                            select(offers).where(
                                offers.c.source_id == sid, offers.c.sku.in_(list(data))
                            )
                        )
                    )
                    .mappings()
                    .all()
                )
            assert len(rows) == len(data)
            items, _ = await c.spec_catalog.commercial([o["product_id"] for o in rows])
            for o in rows:
                pid = o["product_id"]
                product = await c.catalog.product_detail(pid)
                assert product["selected"][0]["vi_state"]["status"] in ("stock", "order")
                offer = items[str(pid)][0]
                buy, public, kind, _ = source_tariffs(offer, {"tax_comparison_mode": "as_listed"})
                assert float(buy.amount) == data[o["sku"]]["prices"]["price"]
                assert (
                    kind == "contract"
                    and float(public.amount) == data[o["sku"]]["prices"]["basePrice"]
                )
                assert product["detail"]["attributes"]["characteristics"]
            await v.upsert(name, [dict(id=str(o["product_id"]), vector=[1.0, 0.0]) for o in rows])
            assert await v.count(name) == len(rows)
            assert report["id"].hex in (await client.get("/journal")).text.replace("-", "")
        back = await c.vi_sync.command(
            sid, "rollback", cycle_id=report["id"], skus=[str(samples[0]["sku"])]
        )
        assert back["withdrawn"] == 1
        with pytest.raises(Conflict):
            await c.vi_sync.command(
                sid, "rollback", cycle_id=report["id"], skus=[str(samples[0]["sku"])]
            )
    finally:
        await v.call("DELETE", f"/collections/{name}")


@postgres
@pytest.mark.skipif(
    not os.getenv("PPC_VI_RATE_TEST"), reason="Проверка процессов в изолированной БД"
)
async def test_common_window_processes(flow):  # noqa: F811
    _, c = flow
    window = RequestWindow(c.settings)
    code = """
from app.settings import Settings
from app.infrastructure.database.vi_rate import RequestWindow
with RequestWindow(Settings()).slot("probe",None) as note:
    note(200,0)
"""
    workers = [await asyncio.create_subprocess_exec(sys.executable, "-c", code) for _ in range(3)]
    assert await asyncio.gather(*(w.wait() for w in workers)) == [0, 0, 0]
    async with c.engine.begin() as conn:
        starts = (
            await conn.scalars(
                text("SELECT started FROM vi_requests WHERE method='probe' ORDER BY started")
            )
        ).all()
        assert len(starts) == 3
        assert (
            min((b - a).total_seconds() for a, b in zip(starts, starts[1:], strict=False)) >= 0.799
        )

    def pause():
        with window.slot("probe", None) as note:
            note(429, 90)
        with pytest.raises(SourceAccessError):
            with window.slot("catalog", None):
                pytest.fail("Пропущена пауза поставщика")

    try:
        await asyncio.to_thread(pause)
    finally:
        async with c.engine.begin() as conn:
            await conn.execute(text("DELETE FROM vi_requests WHERE method='probe'"))
