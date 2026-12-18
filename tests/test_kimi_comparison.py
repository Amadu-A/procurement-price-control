# tests/test_kimi_comparison.py
"""Воспроизведение пар без обращения к платному API и без рабочего кеша."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr

from app import kimi_comparison as experiment
from app.domain.characteristics import Dictionary, install
from app.domain.term_seed import seed
from tests.test_kimi import OFFER, URL, funds, response


@pytest.mark.parametrize("fail", ["ok", "timeout", "limit"])
async def test_pairs_one_ledger_one_snapshot(tmp_path, settings, monkeypatch, fail):
    calls = []
    pages = []
    settings.moonshot_api_key = SecretStr("isolated-demo-credential")

    def handle(request):
        import json

        if request.method == "GET":
            return funds()
        obj = json.loads(request.content)
        calls.append((request.url.path, obj.get("input") or obj["text_query"]))
        if fail == "timeout":
            raise httpx.ReadTimeout("timeout")
        if "input" in obj:
            return httpx.Response(200, json=response(OFFER))
        return httpx.Response(200, json=dict(search_results=[dict(url=URL)]))

    def load(url, settings):
        pages.append(url)
        return dict(
            body=f'<main><h1>{experiment.ITEMS[0][0]}</h1><p class="price">223 руб./шт.</p></main>',
            final=url,
        )

    monkeypatch.setattr(experiment, "load_page", load)
    if fail == "limit":
        settings.kimi_max_cost_usd = 0.084
    client = experiment.RecordedClient(settings, transport=httpx.MockTransport(handle))
    guard = tmp_path / "ledger"
    guard.mkdir()
    rows = experiment.rows()
    for r in rows:
        r["row_id"] = str(r["row_id"])
    config = dict(rows=rows)
    original = await experiment.collect(tmp_path, guard, config, client, True)
    req = {"ok": 10, "timeout": 1, "limit": 2}[fail]
    assert len(calls) == len(original) == len(list(guard.iterdir())) == req
    assert len(pages) == req // 2
    for i in range(req // 2):
        paths = ["/v1/responses", "/v1/tools/search"]
        assert [x[0] for x in calls[2 * i : 2 * i + 2]] == (paths if i % 2 == 0 else paths[::-1])
        queries = dict(calls[2 * i : 2 * i + 2])
        common = "Купить " + rows[i]["name"] + " " + experiment.REGION
        amount = rows[i]["quantity"] + " " + rows[i]["unit"]
        assert queries["/v1/tools/search"] == common + " " + amount
        assert queries["/v1/responses"] == (
            "Товар — "
            + rows[i]["name"]
            + ". Регион — "
            + experiment.REGION
            + ". Нужно "
            + amount.rstrip(".")
            + "."
        )
    if fail == "timeout":
        assert Decimal(experiment.read(tmp_path / "account.json")["spent_or_reserved"]) > 0
    replayed = await experiment.collect(
        tmp_path, guard, config, SimpleNamespace(settings=settings), False
    )
    assert len(calls) == req and len(pages) == req // 2
    assert [r["pages"] for r in replayed] == [r["pages"] for r in original]
    if fail == "ok":
        assert replayed[1]["choices"][0]["total"] == "2230.00"


async def test_source_pinned_once(tmp_path, monkeypatch):
    async def load(conn):
        return seed()

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def connect():
        yield None

    async def extract(rows, cache, save):
        for row in rows:
            cache[str(row["row_id"])] = dict(verified=[])
        await save()

    monkeypatch.setattr(experiment, "snapshot", load)
    mock = AsyncMock(side_effect=extract)
    container = SimpleNamespace(
        engine=SimpleNamespace(connect=connect), spec_names=SimpleNamespace(extract=mock)
    )
    a = await experiment.prepare(container, tmp_path)
    assert await experiment.prepare(container, tmp_path) == a
    mock.assert_awaited_once()
    install(Dictionary.from_snapshot(seed()))


async def test_replay_access_error_uses_original_time(tmp_path, settings):
    from app.domain.catalog import fingerprint

    path = tmp_path / ("1-" + fingerprint(URL) + ".json")
    checked = "2026-01-03T15:00:00+00:00"
    experiment.write(path, dict(status=403, checked_at=checked, error="Ошибка доступа"))
    snapshots = experiment.Snapshots(tmp_path, 1, settings, False)
    entry = dict(mode="search_basic", hits=[dict(url=URL)])
    result = await experiment.evaluate(tmp_path, 1, experiment.rows()[0], entry, snapshots)
    assert result["pages"][0]["checked_at"] == checked
    assert "403" in result["pages"][0]["reason"]


async def test_offline_cli_needs_no_runtime_secrets_or_network(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Для воспроизведения не нужны подключение и ключи")

    monkeypatch.setattr(experiment, "ROOT", tmp_path)
    for symbol in ("Settings", "RecordedClient", "load_page", "Container"):
        monkeypatch.setattr(experiment, symbol, forbidden)
    experiment.write(tmp_path / "dictionary.json", seed())
    experiment.write(
        tmp_path / "experiment.json",
        dict(
            inputs_hash=experiment.fingerprint(experiment.ITEMS),
            region=experiment.REGION,
            rows=experiment.rows(),
        ),
    )
    experiment.write(
        tmp_path / "1-search_basic.json", dict(mode="search_basic", hits=[dict(url=URL)])
    )
    path = tmp_path / ("1-" + experiment.fingerprint(URL) + ".json")
    experiment.write(
        path, dict(status=403, checked_at="2026-01-03T15:00:00+00:00", error="Ошибка доступа")
    )
    result = await experiment.main("replay")
    assert len(result) == 1 and "403" in result[0]["pages"][0]["reason"]
