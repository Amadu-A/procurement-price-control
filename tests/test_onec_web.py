# tests/test_onec_web.py
"""Первая публикация 1С с реальной очередью PostgreSQL и управляемыми ответами продавцов."""

import asyncio
import json
import os
from io import BytesIO
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from openpyxl import load_workbook

from app.application.kimi_port import KimiError
from app.application.specification_online import OnlinePricing
from app.domain.specification_online import schedule
from app.domain.specification_review import initial, make_registry
from app.presentation.onec_contract import Job, PricedDocument, Review
from app.presentation.specification_pricing_api import Options
from tests.test_kimi_cards import HIT, NAME, URL, page
from tests.test_kimi_worker import result
from tests.test_postgres import flow as flow
from tests.test_postgres import ok
from tests.test_specification_onec import BASE
from tests.test_web_export import line, original, tariff

database = pytest.mark.skipif(not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная БД")
AUTO = "/result.json?version=automatic&view=onec"
CURRENT = "/result.json?version=current&view=onec"


def control():
    rows = [line(i) for i in range(5)]
    for row, name in zip(rows, ["Гайка", "Винт", "Реле", NAME, "Шпилька"], strict=True):
        row["name"] = name
    for i, amount in enumerate(["100.00", "50.00"]):
        value = tariff(rows[i]["name"], amount) | dict(
            selectable=True,
            manual_only=False,
            technical_key=str(i),
            offer_id=str(uuid4()),
        )
        if not i:
            value.update(status="matched", pricing_eligibility="automatic", match_status="exact")
        rows[i].update(automatic=value, choices=[value])
    doc = original(rows)
    doc["items"][2]["pricing"]["nearest"] = dict(product_name="Реле без цены")
    doc["items"][4]["pricing"]["nearest"] = dict(product_name="Шпилька", refresh_status="withdrawn")
    return doc


def test_same_plan_as_site_and_errors(settings):
    doc = control()
    rows = make_registry(doc, [2, 3, 4, 5, 6])
    for machine, mode, ids in (
        (True, "all", ["3", "4"]),
        (False, "no_local_offers", ["3", "4"]),
        (False, "all", ["0", "1", "2", "3", "4"]),
    ):
        options = Options(web=True, web_mode=mode).effective(settings, machine=machine)
        state = initial()
        schedule(rows, state, options["web_mode"], options["web_region"])
        assert state["web"]["row_ids"] == ids
        assert state["web"]["status"] == "running"
    doc["items"][3]["characteristic_extraction"] = {"catalog_error": True}
    schedule(make_registry(doc, [2, 3, 4, 5, 6]), state, "no_local_offers", "Москва")
    assert state["web"]["status"] == "paused" and state["web"]["reasons"]["3"] == "local_error"


async def local(flow, doc, *, suffix="?web=true", upload=False, website=False):
    """Только локальный подбор задан фикстурой. Очередь, файлы и чтение идут штатным путём."""
    client, c = flow
    client.headers["Idempotency-Key"] = str(uuid4())
    if not website:
        client.headers["X-API-Key"] = c.settings.onec_api_key.get_secret_value()
    for item in doc["items"]:
        item["pricing"].setdefault("is_estimated", False)
        item["pricing"].setdefault("discount_rule_ids", [])
    source = {
        "items": [
            {k: v for k, v in x.items() if k not in ("pricing", "characteristic_extraction")}
            for x in doc["items"]
        ]
    }
    opts = (
        dict(files={"file": ("a.json", json.dumps(source).encode())})
        if upload
        else dict(json=source)
    )
    url = BASE + ("" if upload else "/import-json") + suffix
    ident = ok(await client.post(url, **opts), 202)["job_id"]
    path = BASE + "/" + ident
    queued = Job.model_validate(ok(await client.get(path)))
    assert queued.status == "queued" and not queued.ready
    if "web=true" in suffix:
        assert not queued.web_complete
    job, _ = await c.jobs.claim(UUID(ident))
    assert ok(await client.get(path))["status"] == "running"
    count = len(doc["items"])
    pending = await c.spec_documents.results(job, doc, list(range(2, count + 2)))
    await c.spec_jobs.finish(
        job,
        dict(
            stage="Завершено",
            currency="RUB",
            budget=True,
            total=count,
            processed=count,
            web_pending=pending,
            result_path=str(job["lease_token"]),
        ),
    )
    assert ok(await client.post(url, **opts), 202)["job_id"] == ident
    return path


async def pending(client, path):
    status = Job.model_validate(ok(await client.get(path)))
    assert status.status == "running" and not status.ready and not status.web_complete
    assert status.available_versions == [] and status.approval_status is None
    for suffix in (
        "/review",
        AUTO,
        CURRENT,
        "/result.json",
        "/result.xlsx",
        "/result.xlsx?version=automatic",
        "/characteristics.json",
    ):
        assert ok(await client.get(path + suffix), 409)["code"] == "pending"
    for method, suffix, extra in (
        (client.patch, "/selection", dict(action="clear", row_id="3")),
        (client.post, "/approve", dict(finish_web=True)),
    ):
        assert (
            ok(await method(path + suffix, json=dict(revision=status.revision, **extra)), 409)[
                "code"
            ]
            == "pending"
        )
    return status


@database
async def test_last_response_and_publication(flow, monkeypatch):
    client, c = flow
    path = await local(flow, control())
    assert (await pending(client, path)).web["skipped"] == 3
    last, release, writing, commit = (asyncio.Event() for _ in range(4))
    calls = []

    async def lookup(payload):
        calls.append(payload["name"])
        if payload["name"] == NAME:
            return dict(result(), offers=[HIT, dict(HIT, url=URL + "-2", price="250")])
        last.set()
        await asyncio.wait_for(release.wait(), 15)
        return result()

    async def seller(url, region, *args, **kwargs):
        card = page("223 ₽/шт." if url == URL else "250 ₽/шт.", url=url)
        card.update(seller="Магазин", region=region)
        card["tariffs"][0].update(availability="available")
        return card

    save = c.spec_documents.save_review

    async def delay(job, state):
        if state.get("automatic_publication"):
            writing.set()
            await asyncio.wait_for(commit.wait(), 15)
        await save(job, state)

    monkeypatch.setattr(c.kimi, "search", lookup)
    monkeypatch.setattr(c.online.client, "page", seller)
    monkeypatch.setattr(c.online, "analysis", None)
    monkeypatch.setattr(c.spec_documents, "save_review", delay)
    assert await c.online.step()
    assert (await pending(client, path)).web["processed"] == 1
    task = asyncio.create_task(c.online.step())
    try:
        await asyncio.wait_for(last.wait(), 10)
        await pending(client, path)
        release.set()
        await asyncio.wait_for(writing.wait(), 10)
        assert (await pending(client, path)).web["processed"] == 2
        await pending(client, path)
    finally:
        release.set()
        commit.set()
        await task
    ready = Job.model_validate(ok(await client.get(path)))
    assert ready.ready and ready.web_complete and ready.status == "succeeded"
    assert ready.available_versions == ["automatic"]
    frozen = ok(await client.get(path + AUTO))
    PricedDocument.model_validate(frozen)
    assert frozen == ok(await client.get(path + CURRENT))
    review = ok(await client.get(path + "/review"))
    Review.model_validate(review)
    for row, item in zip(review["rows"], frozen["items"], strict=True):
        p = item["pricing"]
        assert row["selected_offer_id"] == p["offer_id"]
        assert row["choices"] == p["offers"] and row["web_choices"] == p["web_offers"]
    offer, alternative = frozen["items"][3]["pricing"]["web_offers"]
    assert (
        offer["verified"] and offer["supplier_name"] == "Магазин" and offer["web_offer_url"] == URL
    )
    assert offer["total"] == "223.00" and alternative["total"] == "250.00"
    assert frozen["items"][3]["pricing"]["offer_id"] == offer["offer_id"]
    assert frozen["items"][4]["pricing"]["total"] is None and not review["rows"][4]["web_choices"]
    assert (
        review["summary"]["budget_total"] == frozen["pricing_summary"]["budget_total"] == "373.00"
    )
    book = load_workbook(
        BytesIO((await client.get(path + "/result.xlsx?version=automatic")).content)
    )
    try:
        assert book.active["L5"].value == 223 and book.active["L6"].value is None
        assert book.active["AB5"].hyperlink.target == URL
    finally:
        book.close()
    selected = ok(
        await client.patch(
            path + "/selection",
            json=dict(
                revision=ready.revision,
                action="select",
                row_id="3",
                offer_id=alternative["offer_id"],
            ),
        )
    )
    assert ok(await client.get(path + CURRENT))["pricing_summary"]["budget_total"] == "400.00"
    restarted = ok(
        await client.post(
            path + "/internet", json=dict(revision=selected["revision"], action="start", mode="all")
        )
    )
    assert restarted["web"]["total"] == 2
    assert [r["row_id"] for r in restarted["rows"] if r["web_status"] == "running"] == ["3", "4"]
    for _ in range(2):
        assert await c.online.step()
    status = ok(await client.get(path))
    assert status["web"]["metrics"]["cache_hits"] == 2 and calls == [NAME, "Шпилька"]
    assert ok(await client.get(path + AUTO)) == frozen
    assert (
        ok(await client.get(path + CURRENT))["items"][3]["pricing"]["offer_id"]
        == alternative["offer_id"]
    )
    single = ok(
        await client.post(
            path + "/internet", json=dict(revision=status["revision"], action="start", row_id="0")
        )
    )
    assert single["web"]["total"] == 1 and single["rows"][0]["web_status"] == "running"
    ok(
        await client.post(
            path + "/internet", json=dict(revision=single["revision"], action="cancel")
        )
    )


@database
@pytest.mark.parametrize("suffix", ["", "?web=false", "?web=true&web_mode=all"])
async def test_no_paid_rows(flow, monkeypatch, suffix):
    client, c = flow
    doc = control()
    doc["items"] = doc["items"][:3]
    search = AsyncMock()
    monkeypatch.setattr(c.kimi, "search", search)
    path = await local(flow, doc, suffix=suffix, upload=True)
    status = ok(await client.get(path))
    assert status["ready"] and status["web_complete"]
    if "web=true" in suffix:
        assert status["web"]["skipped"] == 3 and status["web"]["total"] == 0
    else:
        assert status["web"] is None
    assert ok(await client.get(path + AUTO)) == ok(await client.get(path + CURRENT))
    assert not await c.online.step()
    search.assert_not_awaited()


@database
async def test_site_still_shows_early_results(flow):
    client, _ = flow
    path = await local(flow, control(), suffix="?web=true", website=True)
    status = ok(await client.get(path))
    assert status["ready"] and not status["web_complete"]
    assert status["web"]["total"] == 5
    review = ok(await client.get(path + "/review"))
    ok(
        await client.post(
            path + "/internet", json=dict(revision=review["revision"], action="cancel")
        )
    )


@database
@pytest.mark.parametrize(
    "action", ["partial", "resume", "cancel", "failure", "mixed", "restart", "write_error"]
)
async def test_web_lifecycle(flow, monkeypatch, action):
    client, c = flow
    doc = original([line(0), line(1)])
    doc["items"][0]["Caption"] = "Провод"
    doc["items"][1]["Caption"] = "Пружина"
    path = await local(flow, doc)
    search = AsyncMock(return_value=result())
    monkeypatch.setattr(c.kimi, "search", search)
    if action in ("cancel", "partial", "resume"):
        assert await c.online.step()
        search.side_effect = KimiError("quota", "Недостаточно средств")
        assert await c.online.step()
        status = await pending(client, path)
        assert status.web["status"] == "paused" and status.web["paused"]
        assert status.web["processed"] == 1 and not await c.online.step()
        if action == "cancel":
            cancelled = ok(await client.post(path + "/cancel"))
            assert (
                cancelled["status"] == "cancelled"
                and not cancelled["ready"]
                and not cancelled["web_complete"]
            )
            assert (await client.get(path + AUTO)).status_code == 409
            return
        if action == "partial":
            response = ok(
                await client.post(
                    path + "/internet", json=dict(revision=status.revision, action="cancel")
                )
            )
            cancelled = ok(await client.get(path))
            assert cancelled["web"]["status"] == "cancelled" and not cancelled["web_complete"]
            assert not cancelled["ready"] and not cancelled["available_versions"]
            assert (await client.get(path + AUTO)).status_code == 409
            revision = response["revision"]
            assert (
                ok(await client.post(path + "/approve", json=dict(revision=revision)), 409)["code"]
                == "running"
            )
            approved = ok(
                await client.post(path + "/approve", json=dict(revision=revision, finish_web=True))
            )
            assert approved["status"] == "approved"
            assert ok(await client.get(path))["available_versions"] == ["approved"]
            return
        search.side_effect = None
        command = ok(
            await client.post(
                path + "/internet", json=dict(revision=status.revision, action="resume")
            )
        )
        assert command["rows"] == [] and not ok(await client.get(path))["ready"]
        assert await c.online.step()
        assert [x.args[0]["name"] for x in search.await_args_list] == [
            "Провод",
            "Пружина",
            "Пружина",
        ]
    else:
        if action in ("failure", "mixed"):
            problem = KimiError("refused", "Позиция отклонена")
            search.side_effect = [problem, problem if action == "failure" else result()]
        assert await c.online.step()
        if action in ("restart", "write_error"):
            with monkeypatch.context() as mp:
                mp.setattr(
                    c.spec_documents,
                    "publish_automatic",
                    AsyncMock(side_effect=OSError("internal path")),
                )
                assert await c.online.step()
                await pending(client, path)
                if action == "write_error":
                    assert await c.online.step()
                    assert await c.online.step()
            if action == "restart":
                restarted = OnlinePricing(
                    c.spec_jobs, c.spec_documents, c.online.client, c.kimi, c.settings
                )
                assert await restarted.step()
        else:
            assert await c.online.step()
        assert search.await_count == 2
    status = ok(await client.get(path))
    assert not await c.online.step()
    if action in ("failure", "write_error"):
        assert status["status"] == "failed" and not status["ready"] and not status["web_complete"]
        assert status["error"] and "internal path" not in status["error"]
        assert (await client.get(path + AUTO)).status_code == 409
    else:
        assert status["ready"] and status["web_complete"] and status["web"]["processed"] == 2
        frozen = ok(await client.get(path + AUTO))
        PricedDocument.model_validate(frozen)
        if action == "mixed":
            assert status["web"]["errors"] == 1
            assert "отклонена" in frozen["items"][0]["pricing"]["reason"]


@database
async def test_cancel_during_search_discards_late_result(flow, monkeypatch):
    client, c = flow
    path = await local(flow, original([line(0)]))
    sent, complete = asyncio.Event(), asyncio.Event()

    async def lookup(payload):
        sent.set()
        await asyncio.wait_for(complete.wait(), 10)
        return result()

    monkeypatch.setattr(c.kimi, "search", lookup)
    step = asyncio.create_task(c.online.step())
    try:
        await asyncio.wait_for(sent.wait(), 10)
        status = ok(await client.post(path + "/cancel"))
        assert status["status"] == "cancelled" and not status["ready"]
    finally:
        complete.set()
        await step
    assert (await client.get(path + AUTO)).status_code == 409
    assert not await c.online.step()
    assert ok(await client.get(path))["status"] == "cancelled"
