# tests/test_petrovich_host.py
"""Контроль анонимной сессии, отказов и освобождения ресурсов без сети и Chromium."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.infrastructure.sources import petrovich as p
from app.infrastructure.sources import petrovich_host as host
from tests.test_petrovich import CAT, Page, screen

PROFILE = "https://api.petrovich.ru/user/v1.0/profile"


def response(status, url=p.MOSCOW, kind="document", method="GET"):
    request = SimpleNamespace(url=url, resource_type=kind, method=method)
    return SimpleNamespace(status=status, request=request, url=url, headers={"retry-after": "120"})


@pytest.fixture
def watch():
    page = Mock(url=p.MOSCOW, goto=AsyncMock(), evaluate=AsyncMock())
    page.context.route = AsyncMock()
    return host.Watch(page, p.Network(30))


async def test_public_session_after_transient_check(watch):
    def navigate(*args, **kwargs):
        receive = watch.page.on.call_args.args[1]
        receive(response(401))
        assert watch.pending and not watch.confirmed
        receive(response(200))
        receive(response(401, PROFILE, "xhr"))

    watch.page.goto.side_effect = navigate
    watch.page.evaluate.return_value = dict(started=True, city=True, blocked=False)
    await watch.home()
    assert watch.confirmed and not watch.pending
    assert watch.network.report == {"401": 2, "200": 1, "profile_401": 1, "moscow_ready": 1}
    watch.page.goto.assert_awaited_once()


@pytest.mark.parametrize(
    ("status", "started", "city", "blocked"),
    [
        (401, True, True, False),
        (200, False, True, False),
        (200, True, False, False),
        (200, True, True, True),
    ],
)
async def test_profile_does_not_confirm_access(watch, monkeypatch, status, started, city, blocked):
    monkeypatch.setattr(host, "monotonic", Mock(side_effect=[0, 1, 21]))
    monkeypatch.setattr(host.asyncio, "sleep", AsyncMock())
    watch.response(response(status))
    watch.response(response(401, PROFILE, "fetch"))
    watch.page.evaluate.return_value = dict(started=started, city=city, blocked=blocked)
    with pytest.raises(p.Stop):
        await watch.home()
    assert not watch.confirmed
    watch.page.goto.assert_awaited_once()


@pytest.mark.parametrize(
    ("status", "url", "method"),
    [
        (401, PROFILE, "POST"),
        (401, PROFILE + "/orders", "GET"),
        (401, PROFILE.replace("api.", "moscow."), "GET"),
        (401, "https://api.petrovich.ru/catalog/12106/", "GET"),
        (403, p.MOSCOW + "__qrator/validate", "POST"),
        (429, PROFILE, "GET"),
    ],
)
async def test_first_denial_stops_next_navigation(watch, status, url, method):
    watch.response(response(200))
    watch.response(response(status, url + "?redact_me", "xhr", method))
    watch.response(response(403))
    with pytest.raises(p.Stop) as exc:
        await p.Crawl(watch.network, "Москва", None).fetch(watch.page, CAT, 1, CAT.url, set())
    assert exc.value.http_status == status and exc.value.retry_after == 120
    assert not exc.value.temporary and "redact_me" not in str(exc.value)
    assert not watch.network.report["profile_401"]
    watch.page.goto.assert_not_awaited()


@pytest.mark.parametrize("reason", ["captcha", "refused"])
async def test_interstitial_with_http_200_is_not_empty(watch, reason):
    page = Page()
    page.evaluate = AsyncMock(return_value={reason: True})
    watch.targets = {CAT.url}
    watch.response(response(200, CAT.url))
    with pytest.raises(p.Stop):
        await p.Crawl(watch.network, "Москва", None).fetch(page, CAT, 1, CAT.url, set())
    assert page.opened == [CAT.url]


async def test_final_document_401_even_with_old_cards(watch, monkeypatch):
    watch.targets = {CAT.url}
    denied = response(401, CAT.url)
    watch.response(denied)
    watch.page.goto.return_value = denied
    monkeypatch.setattr(p, "observe", AsyncMock(return_value=screen()))
    with pytest.raises(p.Stop) as exc:
        await p.Crawl(watch.network, "Москва", None).fetch(watch.page, CAT, 1, CAT.url, set())
    assert exc.value.http_status == 401 and exc.value.retry_after == 120
    watch.page.goto.assert_not_awaited()


async def test_cross_region_redirect_aborts_session(watch):
    request = response(200, CAT.url.replace(p.MOSCOW, p.SITE)).request
    request.frame = watch.page.main_frame
    route = Mock(request=request, continue_=AsyncMock(), abort=AsyncMock())
    await watch.route(route)
    route.abort.assert_awaited_once()
    route.continue_.assert_not_awaited()
    with pytest.raises(p.Stop):
        watch.check()


async def test_control_session_stays_in_four_categories(monkeypatch, watch):
    @asynccontextmanager
    async def session(network):
        yield watch

    ids = ("12106", "12104", "94777250", "245635348", "999")
    cats = [p.Category(i, i, p.SITE + f"catalog/{i}/", (i,)) for i in ids]
    monkeypatch.setattr(p, "registry", lambda: ({"sha256": "test"}, cats))
    monkeypatch.setattr(host, "browser", session)
    watch.home = AsyncMock()
    reader = asyncio.StreamReader()
    reader.feed_data(b'{"action":"page","category":"999"}\n')
    writer = Mock(drain=AsyncMock())
    with pytest.raises(p.Stop, match="вне реестра"):
        await host.Service().run(reader, writer, control=True)
    assert set(host.CONTROL) == set(ids[:-1])
    watch.page.goto.assert_not_awaited()


async def test_abandoned_profile_cleanup_is_scoped(tmp_path, monkeypatch):
    base = tmp_path / "profiles"
    own = base / "run-abc12345"
    other = base / "personal"
    outside = tmp_path / own.name
    for path in (own, other, outside):
        path.mkdir(parents=True)
    monkeypatch.setattr(host, "profiles", lambda: base)
    monkeypatch.setattr(host.os, "getuid", lambda: own.stat().st_uid, raising=False)
    if not hasattr(host.signal, "SIGKILL"):
        monkeypatch.setattr(host.signal, "SIGKILL", 9, raising=False)
    processes = Mock(side_effect=[[123], []])
    kill = Mock()
    monkeypatch.setattr(host, "owned_processes", processes)
    monkeypatch.setattr(host.os, "kill", kill)
    for path in (other, outside, own):
        await host.discard(path)
    kill.assert_called_once_with(123, host.signal.SIGTERM)
    assert not own.exists() and other.is_dir() and outside.is_dir()
