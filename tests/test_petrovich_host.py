# tests/test_petrovich_host.py
"""Контроль анонимной сессии, отказов и освобождения ресурсов без сети и Chromium."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.infrastructure.sources import petrovich as p
from app.infrastructure.sources import petrovich_host as host
from app.infrastructure.sources.http import retry_delay
from tests import petrovich_simulation as simulation
from tests.test_petrovich import CAT, Page, screen

PROFILE = "https://api.petrovich.ru/user/v1.0/profile"


def response(status, url=p.MOSCOW, kind="document", method="GET"):
    request = SimpleNamespace(url=url, resource_type=kind, method=method)
    return SimpleNamespace(status=status, request=request, url=url, headers={"retry-after": "120"})


@pytest.fixture
def watch():
    page = Mock(url=p.MOSCOW, goto=AsyncMock(), evaluate=AsyncMock())
    page.context.route = AsyncMock()
    page.wait_for_timeout = AsyncMock()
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
    watch.page.goto.assert_awaited_once_with(p.MOSCOW, wait_until="load", timeout=30000)
    watch.page.wait_for_timeout.assert_awaited_once_with(15000)


async def test_no_dom_checks_before_settling(watch):
    watch.response(response(200))

    def stop_during_load(_ms):
        watch.page.evaluate.assert_not_awaited()
        watch.response(response(403, p.MOSCOW + "__qrator/validate", "xhr", "POST"))

    watch.page.wait_for_timeout.side_effect = stop_during_load
    with pytest.raises(p.Stop, match="403"):
        await watch.home()
    watch.page.evaluate.assert_not_awaited()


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
        await simulation.Crawl(watch.network, "Москва", None).fetch(
            watch.page, CAT, 1, CAT.url, set()
        )
    assert exc.value.http_status == status and exc.value.retry_after == 120
    assert not exc.value.temporary and "redact_me" not in str(exc.value)
    assert not watch.network.report["profile_401"]
    watch.page.goto.assert_not_awaited()


@pytest.mark.parametrize(
    ("header", "kind", "seconds"),
    [
        (None, "absent", None),
        ("", "invalid", None),
        ("неизвестно", "invalid", None),
        ("-1", "invalid", None),
        ("1.5", "invalid", None),
        ("1, 2", "invalid", None),
        ("9" * 30, "invalid", None),
        ("Sun, 06 Nov 1994 08:49:37", "invalid", None),
        ("Any, 21 Dec 2026 14:29:00 GMT", "invalid", None),
        ("Fri, 31 Dec 9999 23:59:59 GMT", "invalid", None),
        ("Mon, 21 Dec 2026 14:29:00 GMT +3", "invalid", None),
        ("0", "seconds", 0),
        (" 1 ", "seconds", 1),
        ("120", "seconds", 120),
        ("Mon, 21 Dec 2026 14:29:00 GMT", "date", 120),
        ("Monday, 21-Dec-26 14:29:00 GMT", "date", 120),
        ("Mon Dec 21 14:29:00 2026", "date", 120),
        ("Mon, 21 Dec 2026 14:26:00 GMT", "date", -60),
    ],
)
def test_supplier_deadline_excludes_transport_default(header, kind, seconds):
    observed = datetime(2026, 12, 21, 14, 27, tzinfo=UTC)
    expected = observed + timedelta(seconds=seconds) if seconds is not None else None
    assert p.supplier_retry(header, observed) == (kind, expected)
    assert retry_delay(None) == retry_delay("неизвестно") == 1.0


@pytest.mark.parametrize(
    ("status", "header", "kind"),
    [
        (403, None, "absent"),
        (403, "ошибка", "invalid"),
        (403, "1", "seconds"),
        (429, "120", "seconds"),
        (429, "Mon, 21 Dec 2026 14:29:00 GMT", "date"),
    ],
)
async def test_validation_denial_reaches_worker_without_secrets(watch, status, header, kind):
    denied = response(status, p.MOSCOW + "__qrator/validate?hidden=1", "xhr", "POST")
    denied.headers = {"x-request-id": "private-trace", "set-cookie": "private-cookie"}
    if header is not None:
        denied.headers["retry-after"] = header
    watch.response(response(401))
    watch.response(denied)
    watch.response(response(200))
    block = watch.network.stopped
    assert block.denied and block.retry_after_kind == kind
    assert block.response_id and len(block.response_id) == 16
    reader = asyncio.StreamReader()
    writer = Mock(drain=AsyncMock())
    writer.write.side_effect = reader.feed_data
    await host.reply(
        writer, error=str(block), metrics=dict(watch.network.report), **block.details()
    )
    payload = writer.write.call_args.args[0]
    assert b"private" not in payload and b"hidden" not in payload and b"set-cookie" not in payload
    network = p.Network(10)
    with pytest.raises(p.Stop, match="POST moscow.petrovich.ru/__qrator/validate") as error:
        await p.BrowserChannel(reader, writer, network).request(action="open")
    result = error.value
    assert result.details() == block.details() and result.http_status == status
    if kind == "seconds":
        assert result.retry_at == block.observed_at + timedelta(seconds=int(header))
        assert result.retry_after == int(header)
    elif kind == "date":
        assert result.retry_at == datetime(2026, 12, 21, 14, 29, tzinfo=UTC)
    else:
        assert result.retry_at is None and result.retry_after == 0


async def test_legacy_browser_transport_delay_is_not_a_deadline():
    reader = asyncio.StreamReader()
    writer = Mock(drain=AsyncMock())
    writer.write.side_effect = reader.feed_data
    await host.reply(writer, error="HTTP 403", status=403, retry_after=1.0)
    with pytest.raises(p.Stop) as error:
        await p.BrowserChannel(reader, writer, p.Network(10)).request(action="open")
    assert error.value.denied and error.value.retry_at is None


async def test_failure_during_home_dom_check_wins_over_stale_success(watch):
    watch.response(response(200))

    def stale(*_):
        watch.response(response(403, p.MOSCOW + "__qrator/validate", "xhr", "POST"))
        return dict(started=True, city=True, blocked=False)

    watch.page.evaluate.side_effect = stale
    with pytest.raises(p.Stop, match="HTTP 403"):
        await watch.home()
    assert not watch.confirmed


async def test_navigation_timeout_is_not_reported_as_a_denial(watch):
    watch.page.goto.side_effect = host.BrowserTimeout("private")
    with pytest.raises(p.Stop, match="Таймаут") as error:
        await watch.home()
    assert not error.value.denied and error.value.http_status is None
    assert error.value.retry_at is None and "private" not in str(error.value)
    watch.page.goto.assert_awaited_once()


async def test_denial_after_two_pages_keeps_checkpoints_without_retries(monkeypatch, watch):
    def navigate(url, **kwargs):
        watch.targets = {url}
        watch.page.url = url
        document = response(200, url)
        watch.response(document)
        if url.endswith("?p=2"):
            watch.response(response(403, p.MOSCOW + "__qrator/validate", "xhr", "POST"))
        return document

    async def observe(page, *_):
        number = simulation.page_number(CAT, page.url)
        card = screen()["cards"][0].replace('page="0"', f'page="{number - 1}"')
        next_page = f'<div><a data-test="products-next-button" href="?p={number}"></a></div>'
        return screen(cards=[card.replace("603758", str(number))], pagination=next_page)

    monkeypatch.setattr(simulation, "observe", observe)
    watch.page.goto.side_effect = navigate
    stored = {}
    with pytest.raises(p.Stop, match="HTTP 403"):
        await simulation.Crawl(watch.network, "Москва", AsyncMock()).run(
            [watch.page], [CAT], stored
        )
    assert watch.page.goto.await_count == 3
    assert [entry["number"] for entry in stored[CAT.external_id]] == [1, 2]
    assert stored[CAT.external_id][-1]["next"] == CAT.url + "?p=2"


@pytest.mark.parametrize("reason", ["captcha", "refused"])
async def test_interstitial_with_http_200_is_not_empty(watch, reason):
    page = Page()
    page.evaluate = AsyncMock(return_value={reason: True})
    watch.targets = {CAT.url}
    document = response(200, CAT.url)
    document.headers["x-correlation-id"] = "private-trace"
    watch.response(document)
    with pytest.raises(p.Stop) as error:
        await simulation.Crawl(watch.network, "Москва", None).fetch(page, CAT, 1, CAT.url, set())
    assert error.value.denied and error.value.http_status == 200
    assert error.value.retry_after == 120 and error.value.response_id
    assert "private-trace" not in repr(watch.network.document)
    assert page.opened == [CAT.url]


async def test_final_document_401_even_with_old_cards(watch, monkeypatch):
    watch.targets = {CAT.url}
    denied = response(401, CAT.url)
    watch.response(denied)
    watch.page.goto.return_value = denied
    monkeypatch.setattr(simulation, "observe", AsyncMock(return_value=screen()))
    with pytest.raises(p.Stop) as exc:
        await simulation.Crawl(watch.network, "Москва", None).fetch(
            watch.page, CAT, 1, CAT.url, set()
        )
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

    @asynccontextmanager
    async def tools(page):
        yield host.mcp.Catalog(None, None)

    monkeypatch.setattr(host.mcp, "catalog", tools)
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
