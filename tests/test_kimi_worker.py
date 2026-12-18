# tests/test_kimi_worker.py
"""Сбои, явное разрешение отправки и расходы очереди без обращения к Kimi."""

from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application.kimi_port import KimiError
from app.application.specification_online import OnlinePricing
from app.application.specification_review import SpecificationReview
from app.domain.specification_online import cancel, schedule
from app.domain.specification_review import InvalidSelection, initial
from app.infrastructure.specification_web import OnlineClient
from app.infrastructure.storage import Storage
from tests.test_specification_online import JOB, REGION, source


def result():
    return dict(
        offers=[],
        errors=[],
        metrics=dict(requests=1, input_tokens=1000, output_tokens=200, web_search_call=1),
    )


@pytest.fixture
def queue(settings, tmp_path):
    class Queue:
        @asynccontextmanager
        async def locked(self, *args):
            yield self.job, None

        @asynccontextmanager
        async def web_dispatch(self):
            yield True

        async def review_state(self, job):
            return deepcopy(self.state)

        async def save_review(self, job, state):
            self.state = deepcopy(state)

    q = Queue()
    q.job = dict(
        JOB,
        actor="tester",
        filename="input.json",
        progress={},
        status="succeeded",
        finished_at=datetime.now(UTC),
    )
    q.rows = [source(row_id=str(i), name="Болт M" + str(n)) for i, n in enumerate([8, 10, 12, 8])]
    q.state = initial()
    q.observation = AsyncMock(return_value="f.json")
    q.registry = AsyncMock(return_value=q.rows)
    q.pending_web = AsyncMock(return_value=(q.job["id"], "tester"))
    q.mark_web = AsyncMock()
    q.kimi = SimpleNamespace(search=AsyncMock(return_value=result()), safe_input=lambda data: True)
    schedule(q.rows, q.state, "all", REGION)
    q.online = OnlinePricing(q, q, OnlineClient(settings, Storage(tmp_path)), q.kimi, settings)
    q.review = SpecificationReview(q, q, None, settings, q.online)
    return q


async def test_attempts_and_cache(queue, settings):
    q = queue
    settings.kimi_max_attempts = 2
    for _ in range(3):
        await q.online.step()
    assert q.kimi.search.await_count == 2
    assert q.state["web"]["status"] == "paused"
    assert q.state["web"]["processed"] == 3 and q.state["web"]["metrics"]["unique_queries"] == 3
    assert Decimal(q.state["kimi_usage"]["cost"]) == Decimal("0.018")
    cancel(q.state)
    schedule(q.rows, q.state, "all", REGION, "0")
    await q.online.step()
    assert q.state["web"]["metrics"]["cache_hits"] == 1 and q.kimi.search.await_count == 2


async def test_cost_guard(queue, settings):
    settings.kimi_max_cost_usd = 0.005
    await queue.online.step()
    await queue.online.step()
    queue.kimi.search.assert_not_awaited()
    assert queue.state["web"]["status"] == "paused"


@pytest.mark.parametrize("reason", ["timeout", "auth", "model", "rate", "quota", "not_configured"])
async def test_stop_first_failure(queue, reason):
    q = queue
    q.kimi.search.side_effect = KimiError(
        reason, "Ошибка", retry_after=30, metrics=dict(requests=1)
    )
    await q.online.step()
    await q.online.step()
    q.kimi.search.assert_awaited_once()
    assert q.state["web"]["status"] == "paused" and q.state["web"]["processed"] == 0
    with pytest.raises(InvalidSelection):
        await q.review.internet(None, None, dict(revision=0, action="resume"))


async def test_parallel_pause(queue):
    q = queue
    await q.online.step()
    batch = await q.online.plan(q.job, q.rows, q.state)
    assert len(batch) == 2
    first, second = batch
    q.kimi.search.side_effect = [KimiError("timeout", "Сбой", metrics=dict(requests=1)), result()]
    for group in batch:
        await q.online.publish((None, None), group, await q.online.process(q.job, q.rows, group))
        if group is first:
            with pytest.raises(InvalidSelection):
                await q.review.internet(None, None, dict(revision=0, action="resume"))
    assert q.state["web"]["processed"] == 3
    assert list(q.state["web"]["todo"]) == ["1"]
    assert q.state["web"]["status"] == "paused" and not q.state["web"]["inflight"]


@pytest.mark.parametrize("action", ["old", "restart", "cancelled", "approved"])
async def test_late_and_interrupted(queue, action):
    q = queue
    (group,) = await q.online.plan(q.job, q.rows, q.state)
    if action == "old":
        q.state["web"].pop("provider")
    if action in ("old", "restart"):
        await q.online.step()
        q.kimi.search.assert_not_awaited()
        assert q.state["web"]["status"] == ("paused" if action == "restart" else "cancelled")
        return
    cancel(q.state)
    if action == "approved":
        q.state["status"] = "approved"
    before = deepcopy(q.state["web"])
    await q.online.publish((None, None), group, await q.online.process(q.job, q.rows, group))
    assert q.state["web"] == before and not q.state["online"]
    if action == "cancelled":
        assert Decimal(q.state["kimi_usage"]["cost"]) > 0


async def test_bulk_requires_opt_in(queue):
    q = queue
    q.state = initial()
    with pytest.raises(InvalidSelection, match="Включите"):
        await q.review.internet(None, None, dict(revision=0, action="start"))
    q.kimi.search.assert_not_awaited()


async def test_reserve_parallel_timeout_and_later_cached_rows(queue, settings):
    q = queue
    settings.kimi_search_mode = "search_basic"
    settings.kimi_max_cost_usd = 0.004
    answer = dict(offers=[], errors=[], metrics={"requests": 1, "basic_search": 1})
    q.kimi.search.return_value = answer
    await q.online.step()
    q.kimi.search.side_effect = KimiError("timeout", "сбой", metrics={"requests": 1})
    await q.online.step()
    limit = q.state["kimi_usage"]
    assert limit["cost"] == "0.002" and list(limit["reserved"].values()) == ["0.002"]
    assert q.kimi.search.await_count == 2
    web = q.state["web"]
    later = q.online.groups(q.job, q.rows, web)[-1]
    q.online.client.put(q.online.client.path("kimi", later["digest"]), answer, 72)
    web["status"] = "running"
    await q.online.step()
    await q.online.step()
    assert q.kimi.search.await_count == 2 and q.state["web"]["status"] == "paused"
    assert list(q.state["web"]["todo"]) == ["1"] and q.state["web"]["metrics"]["cache_hits"] == 1


def test_separate_meter_and_query_keys(settings):
    from app.application.kimi_meter import amounts, reservation
    from app.application.kimi_port import query
    from app.application.specification_online import cache_key, inputs

    item = inputs(
        source(name="ABC M-122", article="M-12", brand="abc", note="только внутри"), REGION
    )
    assert query(item) == "Купить ABC M-122 M-12 Москва 48 шт."
    a, b = "responses_lite", "search_basic"
    assert cache_key("x", "m", item, a) != cache_key("x", "m", item, b)
    assert cache_key("x", "m", item, b) == cache_key("x", "n", item, b)
    assert cache_key("x", "m", item, b) != cache_key("x", "n", dict(item, unit="кг"), b)
    assert cache_key("x", "m", item, a) != cache_key("x", "n", item, a)
    metrics = dict(
        basic_search=1,
        web_search_call=2,
        input_tokens=1000,
        cached_tokens=100,
        output_tokens=100,
        reasoning_tokens=50,
        cache_write_tokens=200,
    )
    assert amounts(metrics, settings, a) == (Decimal("0.010"), Decimal("0.00282"))
    assert amounts(metrics, settings, b) == (Decimal("0.002"), 0)
    assert reservation(settings, a, item) > Decimal("0.07")


async def test_filtered_same_query_is_applied_only_to_target(queue):
    from tests.test_seller_analysis import basket

    q = queue
    q.rows = basket()
    q.registry.return_value = q.rows
    q.state = initial()
    schedule(q.rows, q.state, "no_local_offers", REGION)
    await q.online.step()
    q.kimi.search.assert_awaited_once()
    assert list(q.state["online"]) == ["3"]
    assert q.state["web"]["metrics"]["unique_queries"] == 1
    assert q.state["web"]["processed"] == 1 and q.state["web"]["skipped"] == 3
    q.state = initial()
    schedule(q.rows[:3], q.state, "no_local_offers", REGION)
    await q.online.step()
    assert not q.state.get("kimi_usage")
    q.kimi.search.assert_awaited_once()


async def test_unfinished_legacy_search_needs_explicit_confirmation(queue):
    q = queue
    q.state["web"].pop("pipeline")
    await q.online.step()
    assert q.state["web"]["status"] == "paused"
    q.kimi.search.assert_not_awaited()


async def test_saved_paid_cache_survives_parser_change_and_pdf_is_not_loaded(queue):
    from app.application.specification_online import cache_key, inputs

    q = queue
    q.state = initial()
    schedule(q.rows, q.state, "all", REGION, "0")
    key = cache_key(
        q.job["actor"],
        q.online.s.kimi_model,
        inputs(q.rows[0], REGION),
        q.online.s.kimi_search_mode,
        legacy=True,
    )
    prior = q.online.client.path("kimi", key)
    q.online.client.put(
        prior, dict(offers=[dict(url="https://shop.example/manual.pdf?r=2")], errors=[]), 48
    )
    q.online.client.page = AsyncMock()
    await q.online.step()
    q.kimi.search.assert_not_awaited()
    q.online.client.page.assert_not_awaited()
    assert q.state["kimi_usage"]["attempts"] == 0 and q.state["web"]["metrics"]["cache_hits"] == 1
    assert not q.state["online"]["0"]["choices"] and q.state["online"]["0"]["status"] == "empty"
    assert q.state["online"]["0"]["reason"].startswith("Подходящих предложений нет")
    report = q.observation.await_args.args[-1]
    assert report["source_hash"] == key and report["execution"] == "cache"
    assert report["source_count"] == 1 and report["pages"][0]["decision"] == "excluded"
    assert q.online.client.get(prior)["offers"]
