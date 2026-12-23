# tests/test_petrovich_registry.py
"""Настоящий план Москвы, подменены только поставщик ответов и ожидания между запросами."""

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import UUID

import pytest
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select

from app.infrastructure.database.schema import (
    jobs,
    listing_pages,
    observations,
    offers,
    price_lists,
    versions,
)
from app.infrastructure.sources import petrovich as p
from app.infrastructure.sources import petrovich_access as access
from app.infrastructure.sources import petrovich_registry as reg
from app.workers.imports import process as worker_process
from tests import test_petrovich_acceptance as acceptance
from tests.test_diagnose_petrovich import Tools, parse, sample
from tests.test_petrovich_acceptance import isolated  # noqa: F401
from tests.test_postgres import flow, ok  # noqa: F401

FIRST = reg.Page("123", "msk", 1, "products", 3, 2, ("101", "102"), None, "a")


@pytest.mark.parametrize(
    "changes",
    [
        dict(city="spb"),
        dict(section="234"),
        dict(number=3),
        dict(cursor="z"),
        dict(codes=("102", "101")),
        dict(following="a"),
        dict(total=0),
        dict(total=4),
        dict(codes=("102",)),
        dict(kind="empty"),
        dict(kind="navigation"),
        dict(kind="error"),
        dict(size=1),
        dict(codes=("0",)),
        dict(codes=()),
        dict(codes=("103", "104")),
    ],
)
def test_bad_page_not_completed(changes):
    section = reg.Section("123")
    section.check(FIRST)
    last = replace(FIRST, number=2, codes=("103",), cursor="a", following=None)
    with pytest.raises(p.SourceFormatError):
        section.check(replace(last, **changes))
    assert not section.done


@pytest.mark.parametrize("status", [401, 403, 406, 429])
async def test_pause_no_retries(status):
    call = AsyncMock(side_effect=p.SourceAccessError("Запрет", status, retry_after=10))
    with pytest.raises(p.Stop) as exc:
        await reg.request(AsyncMock(), AsyncMock(), call)
    assert exc.value.denied and exc.value.retry_at > datetime.now(UTC)
    call.assert_awaited_once()


async def test_request_limits_and_bad_json(monkeypatch):
    sleeps = AsyncMock()
    monkeypatch.setattr(reg.asyncio, "sleep", sleeps)
    clock = reg.Pace()
    call = AsyncMock(side_effect=[p.SourceAccessError("Сбой", 503)] * 3)
    with pytest.raises(p.Stop):
        await reg.request(clock, AsyncMock(), call)
    assert call.await_count == 3 and sleeps.await_count == 5
    assert all(1.9 < c.args[0] <= 4 for c in sleeps.await_args_list)
    invalid = AsyncMock(side_effect=json.JSONDecodeError("Ошибка", "", 0))
    with pytest.raises(p.SourceFormatError, match="JSON"):
        await reg.request(clock, AsyncMock(), invalid)
    invalid.assert_awaited_once()


def test_notices(tmp_path, monkeypatch):
    path = tmp_path / "pause.json"
    monkeypatch.setattr(access, "PUBLIC", tmp_path / "petrovich-state/access.json")
    assert access.notice()
    path.write_text('{"status":403}')
    access.project(path)
    assert "403" in access.notice()
    path.write_text(
        json.dumps(
            {"status": 429, "retry_at": (datetime.now(UTC) - timedelta(seconds=30)).isoformat()}
        )
    )
    access.project(path)
    assert not access.notice()
    path.unlink()
    access.project(path)
    assert not access.notice()


EXTRA = tuple(str(i) for i in range(50000, 50021))


class Provider:
    def __init__(self, ids):
        self.ids = ids
        self.actions = []
        self.tools = Tools()
        self.pages = []
        self.broken = True

    def restriction(self):
        return ""

    @asynccontextmanager
    async def session(self, job):
        assert job["parameters"]["coverage"] == "registry"
        yield self

    async def page(self, section, number, cursor):
        self.pages.append((section, number))
        if section == self.ids[0]:
            assert cursor == (None if number == 1 else "next")
            codes = ("603758", "603759") if not cursor else ("603759", "10011")
            return reg.Page(
                section, "msk", number, "mixed", 3, 2, codes, cursor, "next" if not cursor else None
            )
        if section == self.ids[1]:
            return reg.Page(section, "msk", 1, "products", 2, 2, ("603758", "10012"))
        if section == self.ids[2]:
            if self.broken:
                self.broken = False
                raise json.JSONDecodeError("Ошибка", "", 0)
            return reg.Page(section, "msk", 1, "navigation", 0, 2, ())
        if section == self.ids[3]:
            return reg.Page(section, "msk", 1, "products", len(EXTRA), len(EXTRA), EXTRA)
        return reg.Page(section, "msk", 1, "empty", 0, 2, ())

    async def card(self, ident):
        self.actions.append(ident)
        if ident == EXTRA[0]:
            body, result = sample(ident)
            product = body["data"]["product"]
            result.update(
                title=acceptance.TITLE, brand="Testbrand", mpn=acceptance.ARTICLE, price_rub=1125
            )
            product["title"] = result["title"]
            product["price"]["retail"] = 1125
            for i, (name, value) in enumerate(
                (("Бренд", "Testbrand"), ("Артикул производителя", acceptance.ARTICLE)), 3
            ):
                result["specs"][i] = dict(label=name, value=value)
                product["properties"][i] = dict(title=name, value=value)
            return parse(body, result, ident)
        return (await self.tools.request("card", code=ident))["item"]


async def ui_click(client, sid):
    endpoint = f"/api/v1/sources/{sid}/refresh"
    if sys.platform != "win32":
        return UUID(ok(await client.post(endpoint), 202)["id"])
    loop = asyncio.get_running_loop()
    ids = []

    def visit():
        def serve(route):
            request = route.request
            parts = urlsplit(request.url)
            assert parts.hostname == "testserver"
            if request.method == "POST":
                assert parts.path == endpoint and not ids
                result = asyncio.run_coroutine_threadsafe(
                    client.post(
                        endpoint, headers={"X-CSRF-Token": request.headers["x-csrf-token"]}
                    ),
                    loop,
                ).result(20)
                ids.append(UUID(ok(result, 202)["id"]))
            else:
                result = asyncio.run_coroutine_threadsafe(
                    client.get(parts.path, params=parts.query), loop
                ).result(20)
            route.fulfill(
                status=result.status_code,
                content_type=result.headers.get("content-type"),
                body=result.content,
            )

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="msedge")
            try:
                page = browser.new_page()
                page.route("**/*", serve)
                page.goto(f"http://testserver/suppliers?q=Петрович#listing-{sid}")
                section = page.locator(f'[data-listing="{sid}"]')
                section.get_by_role("button", name="Обновить каталог").click(timeout=7000)
                expect(section.get_by_text("Остановить обход")).to_be_visible(timeout=7000)
            finally:
                browser.close()

    await asyncio.to_thread(visit)
    return ids[0]


@pytest.mark.skipif(
    not (
        os.getenv("PPC_TEST_POSTGRES_PORT")
        and os.getenv("PPC_TEST_QDRANT_PORT")
        and os.getenv("PPC_TEST_POSTGRES_DB", "").startswith("procurement_quality_registry")
    )
    or not p.REGISTRY.is_file(),
    reason="Нужны отдельные PostgreSQL procurement_quality_registry, Qdrant и реестр из examples",
)
async def test_registry_real_ui_and_persistence(isolated, monkeypatch):  # noqa: F811
    client, c = isolated
    monkeypatch.delenv("PPC_TEST_AMQP_URL", raising=False)
    adapter = c.jobs.registry
    meta, cats = p.checked_registry()
    ids = [cat.external_id for cat in cats]
    assert len(set(ids)) == 2775 and cats[0].parent and meta["parents"] == 462
    sid = await adapter.register()
    path = f"/api/v1/sources/{sid}/refresh"

    async def state():
        async with c.engine.connect() as db:
            rows = await db.execute(
                select(
                    offers.c.source_item_key,
                    offers.c.id,
                    offers.c.product_id,
                    offers.c.current_version_id,
                    versions.c.retail_price,
                )
                .join(versions, versions.c.id == offers.c.current_version_id)
                .where(offers.c.source_id == sid)
            )
            return {r.source_item_key: r for r in rows}

    async def process(job_id):
        async with acceptance.delivery(c, job_id) as message:
            await worker_process(c, message)
        return await c.jobs.get(job_id)

    assert (await client.post(path)).status_code == 409
    assert p.MISSING_LIST in (await client.get("/suppliers", params={"q": "Петрович"})).text
    async with c.engine.connect() as db:
        assert not await db.scalar(select(jobs.c.id).where(jobs.c.source_id == sid))
    provider = Provider(ids)
    monkeypatch.setattr(adapter, "provider", provider)

    async def fast(_self):
        pass

    monkeypatch.setattr(reg.Pace, "wait", fast)
    ident = await ui_click(client, sid)
    assert UUID(ok(await client.post(path), 202)["id"]) == ident
    async with c.engine.connect() as db:
        plan = (
            await db.execute(select(listing_pages).where(listing_pages.c.job_id == ident))
        ).one()
        assert plan.category == "@plan" and plan.records == ids
        assert plan.checkpoint["registry_sha256"] == p.REGISTRY_SHA
    cancel = f"/api/v1/jobs/{ident}/listing/cancel"
    ok(await client.post(cancel), 202)
    resume = cancel.replace("/cancel", "/resume")
    assert ok(await client.post(resume), 202)["id"] == str(ident)
    failed = await process(ident)
    assert failed["status"] == "failed" and failed["progress"]["http_status"] == 403, failed
    assert failed["progress"]["cards_saved"] == 1 and not await state()
    provider.tools.refusal = False
    ok(await client.post(resume), 202)
    original = adapter.publication

    def crash():
        pub = original()
        commit = pub.publish

        async def lost_ack(*args):
            await commit(*args)
            raise ConnectionError("Остановка worker после COMMIT")

        pub.publish = lost_ack
        return pub

    monkeypatch.setattr(adapter, "publication", crash)
    after_commit = await process(ident)
    assert after_commit["status"] == "failed" and after_commit["progress"].get("batches") == 1, (
        after_commit
    )
    first = await state()
    assert len(first) == 1 and first["603758"].retail_price == 502
    monkeypatch.setattr(adapter, "publication", original)
    ok(await client.post(resume), 202)
    broken = await process(ident)
    assert broken["status"] == "failed" and "JSON" in broken["error"], broken
    assert broken["progress"]["completed"] == 2
    assert len(await state()) == 4 and not (await c.catalog.get_source(sid))["next_refresh_at"]
    ok(await client.post(resume), 202)
    accepted = await process(ident)
    assert accepted["status"] == "succeeded", accepted
    report = accepted["progress"]
    assert report["reconciled"] and report["cards_published"] == 25 and report["duplicates"] == 2
    assert report["completed"] == 2775 and report["empty"] == 2771 and report["navigation"] == 1
    assert (
        report["batches"] == 6
        and report["pages"] == 2776
        and report["pairs"] == report["saved_pairs"] == 150
    )
    assert report["retail_prices"] == 24 and report["missing_prices"] == 1
    assert provider.actions == ["603758", "603759", "603759", "10011", "10012", *EXTRA]
    assert len(provider.pages) == 2777 and set(k for k, n in provider.pages) == set(ids)
    active = await c.catalog.get_source(sid)
    assert active["refresh_interval_hours"] == 168
    report_slot = active["next_refresh_at"]
    assert report_slot.astimezone(reg.MOSCOW).strftime("%w %H:%M") == "6 00:05"
    saved = await state()
    assert first["603758"] == saved["603758"] and saved["603759"].retail_price is None
    async with c.engine.connect() as db:
        price = (await db.execute(select(price_lists).where(price_lists.c.job_id == ident))).one()
        raw = (
            await db.execute(
                select(observations.c.original_payload).where(
                    observations.c.price_list_id == price.id,
                    observations.c.source_item_key == "603758",
                )
            )
        ).scalar_one()
        assert (
            raw["categories"] == ids[:2]
            and len(raw["param"]) == 6
            and raw["param"][1] == raw["param"][2]
        )
        assert len(c.storage.path(price.path).read_text(encoding="utf-8").splitlines()) == 25
    changed = {str(r.product_id) for r in saved.values()}
    assert await acceptance.index(c, changed, monkeypatch) == len(changed)
    target = await c.vectors.alias_target(c.vectors.alias)
    monkeypatch.setattr(acceptance, "CODE", EXTRA[0])
    rows = await acceptance.stored(c, sid)
    await acceptance.verify_price(client, c, sid, rows[EXTRA[0]], monkeypatch)
    repeat = await process(UUID(ok(await client.post(path), 202)["id"]))
    assert repeat["status"] == "succeeded" and repeat["progress"]["new_versions"] == 0, repeat
    assert await state() == saved and len(provider.actions) == 51
    assert await c.indexing.batch(target, sorted(changed), 2) == 0
    assert (await c.catalog.get_source(sid))["next_refresh_at"] == report_slot
