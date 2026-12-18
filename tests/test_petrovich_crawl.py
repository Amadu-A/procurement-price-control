# tests/test_petrovich_crawl.py
"""Автономный обход без сети. Обрыв имитируется до сохранения строк и контрольной точки."""

import asyncio
import json
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.infrastructure.sources import petrovich as p
from tests.test_petrovich import CAT, Page, screen


def card(code, number=1):
    return (
        f'<div data-test="catalog-listing-item" data-item-code="{code}" data-item-page="{number - 1}">'
        f'<a data-test="product-link" href="/product/{code}/">'
        f'<span data-test="product-title">Труба {code}</span></a>'
        '<span data-test="product-no-price">По запросу</span></div>'
    )


def synthetic(path):
    def node(code, *children):
        return dict(
            name=f"Раздел {code}",
            external_id=str(code),
            source_url=p.SITE + f"catalog/{code}/",
            children=children,
        )

    # Повторный узел 7 сам пропускается, но его новый дочерний раздел 1 нужен.
    nodes = [node(5, node(7, node(3)), node(9)), node(7, node(1))]
    data = dict(source=dict(key=p.KEY), complete=False, nodes=nodes)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def urls(nodes):
    for node in nodes:
        yield node["source_url"]
        yield from urls(node["children"])


def test_registry_validates_repeated_pairs_before_skipping(tmp_path):
    path = synthetic(tmp_path / "registry.json")
    _, categories = p.registry(path)
    assert [c.external_id for c in categories] == ["5", "7", "3", "9", "1"]
    assert categories[1].path == ("Раздел 5", "Раздел 7")
    assert categories[-1].path == ("Раздел 7", "Раздел 1")
    data = json.loads(path.read_bytes())
    data["nodes"][-1]["source_url"] = p.SITE + "catalog/9/"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(p.SourceFormatError):
        p.registry(path)


@pytest.fixture
def browser_request():
    page = Page()
    page.main_frame = SimpleNamespace(page=page)
    network = p.Network(10)
    network.navigation[page] = CAT.url

    async def deliver(url, resource="document", method="GET"):
        req = SimpleNamespace(
            frame=page.main_frame,
            resource_type=resource,
            url=url,
            method=method,
            all_headers=AsyncMock(return_value={}),
            post_data_buffer=None,
        )
        route = SimpleNamespace(request=req, fulfill=AsyncMock(), abort=AsyncMock())
        await network.route(route)
        return route

    return network, deliver


async def test_dns_stops_without_another_request(monkeypatch, browser_request):
    resolve = MagicMock(side_effect=socket.gaierror(socket.EAI_NONAME, "DNS"))
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    network, deliver = browser_request
    for _ in range(2):
        request = await deliver(CAT.url)
        request.abort.assert_awaited_once()
    resolve.assert_called_once()
    assert isinstance(network.stopped, p.Stop) and "DNS" in str(network.stopped)


async def test_network_forwards_401_and_stops_on_final_refusal(monkeypatch, browser_request):
    verification = p.SITE + "__qrator/validate"
    challenge = b"<html>check in progress</html>"
    sent = []

    def handle(request):
        sent.append((request.method, str(request.url)))
        if request.method == "GET":
            return httpx.Response(401, content=challenge, headers={"content-type": "text/html"})
        return httpx.Response(403, headers={"retry-after": "600"})

    monkeypatch.setattr(p, "PinnedTransport", lambda: httpx.MockTransport(handle))
    network, deliver = browser_request
    first = await deliver(CAT.url)
    assert network.stopped is None
    response = first.fulfill.await_args.kwargs
    assert response["status"] == 401 and response["body"] == challenge
    assert response["headers"]["content-type"] == "text/html"
    first.abort.assert_not_awaited()

    refused = await deliver(verification, "xhr", "POST")
    refused.abort.assert_awaited_once()
    assert network.stopped.http_status == 403
    assert "POST petrovich.ru/__qrator/validate" in str(network.stopped)
    assert network.stopped.retry_after == 600 and not network.stopped.temporary
    blocked = await deliver(CAT.url)
    blocked.abort.assert_awaited_once()
    assert sent == [("GET", CAT.url), ("POST", verification)]
    assert network.report["401"] == network.report["403"] == 1


@pytest.mark.parametrize("error", [None, asyncio.CancelledError, TimeoutError, p.Stop])
async def test_single_grid_tab_and_close(monkeypatch, error):
    session = "b" * 32
    requests = []

    def handle(request):
        requests.append((request.method, request.url.path))
        return httpx.Response(200, json={"value": {"sessionId": session}})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        p.httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(handle))
    )
    page = Page()
    context = MagicMock(new_page=AsyncMock(return_value=page), route=AsyncMock(), close=AsyncMock())
    browser = MagicMock(new_context=AsyncMock(return_value=context), close=AsyncMock())
    manager = MagicMock()
    manager.__aenter__.return_value.chromium.connect_over_cdp = AsyncMock(return_value=browser)
    monkeypatch.setattr(p, "async_playwright", lambda: manager)

    async def open_session():
        async with p.tabs("http://grid.example", p.Network(10)) as tabs:
            assert tabs == [page]
            if error:
                raise error("Остановка")

    if error:
        with pytest.raises(error):
            await open_session()
    else:
        await open_session()
    context.new_page.assert_awaited_once()
    context.close.assert_awaited_once()
    browser.close.assert_awaited_once()
    assert requests == [("POST", "/session"), ("DELETE", f"/session/{session}")]


@pytest.mark.parametrize(
    "real",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                not p.REGISTRY.is_file(), reason="Реестр поставщика в examples не входит в Git"
            ),
        ),
    ],
    ids=["synthetic", "registry"],
)
async def test_two_weekly_runs_and_midpoint_crash(tmp_path, monkeypatch, real):
    path = p.REGISTRY if real else synthetic(tmp_path / "registry.json")
    expected = list(dict.fromkeys(urls(json.loads(path.read_bytes())["nodes"])))
    assert len(expected) == (2775 if real else 5)
    midpoint = len(expected) // 2
    active = maximum = 0
    waits = []

    class Tab(Page):
        async def goto(self, url, **kw):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            try:
                await asyncio.sleep(0)
                return await super().goto(url, **kw)
            finally:
                active -= 1

    async def observe(page, seconds, network):
        waits.append(seconds)
        code = page.url.split("/")[-2]
        return screen(pagination="", total=1, cards=[card(code)])

    monkeypatch.setattr(p, "observe", observe)
    crash = True

    async def week():
        _, categories = p.registry(path)
        completed = []
        stored = {}

        async def save(key, entry, items):
            nonlocal crash
            assert entry["url"] == expected[len(completed)]
            assert entry["state"] == "products" and entry["next"] is None
            assert entry["codes"] == [key] and items[0]["code"] == key
            assert "<div" not in json.dumps([entry, items])
            if crash and len(completed) == midpoint:
                crash = False
                raise asyncio.CancelledError
            completed.append(entry["url"])
            stored[key] = [entry]

        if crash:
            interrupted = Tab()
            with pytest.raises(asyncio.CancelledError):
                await p.Crawl(p.Network(10), "Москва", save).run([interrupted], categories, {})
            assert interrupted.opened == expected[: midpoint + 1]
            assert completed == expected[:midpoint]

        remaining = expected[len(completed) :]
        page = Tab()
        history = json.loads(json.dumps(stored))
        await p.Crawl(p.Network(10), "Москва", save).run([page], categories, history)
        assert page.opened == remaining and completed == expected

    await week()
    await week()
    assert maximum == 1 and waits == [10] * (2 * len(expected) + 1)


async def test_resume_button_rebuilds_dom_without_republishing(monkeypatch):
    button = '<div><button data-test="products-next-button">Дальше</button></div>'
    waits, committed, history = [], [], {}

    async def observe(page, seconds, network):
        waits.append(seconds)
        number = page.number + 1
        # Нажатие загружает вниз. Адрес прежний, ранее видимые карточки остаются в DOM.
        return screen(
            pagination=button if number < 3 else "",
            total=3,
            cards=[card(i, i) for i in range(1, number + 1)],
        )

    async def save(key, entry, items):
        committed.append((entry["number"], [i["code"] for i in items]))
        history.setdefault(key, []).append(entry)

    monkeypatch.setattr(p, "observe", observe)
    first = Page()
    await p.Crawl(p.Network(10), "Москва", save, limit=2).run([first], [CAT], {})
    assert first.clicks == 1 and history[CAT.external_id][-1]["next"] == "button"
    second = Page()
    await p.Crawl(p.Network(10), "Москва", save).run(
        [second], [CAT], json.loads(json.dumps(history))
    )
    assert first.opened == second.opened == [CAT.url] and second.clicks == 2
    assert waits == [10, 6, 10, 6, 6]
    assert committed == [(1, ["1"]), (2, ["2"]), (3, ["3"])]


@pytest.mark.parametrize("restart", [False, True])
async def test_incomplete_count_does_not_finish_category(monkeypatch, restart):
    next_category = p.Category("2", "Другое", p.SITE + "catalog/2/", ("Другое",))
    states = []

    async def observe(page, seconds, network):
        if page.url == CAT.url:
            return screen(cards=[card(1)], total=3)
        if page.url == CAT.url + "?p=1":
            return screen(cards=[card(1, 2), card(2, 2)], pagination="")
        return screen(cards=[card(7)], pagination="", total=1)

    async def save(key, entry, items):
        states.append((key, entry["number"], entry["state"]))

    monkeypatch.setattr(p, "observe", observe)
    history = {}
    if restart:
        await p.Crawl(p.Network(10), "Москва", save, limit=1).run([Page()], [CAT], history)
        assert history[CAT.external_id][0]["total"] == 3
    await p.Crawl(p.Network(10), "Москва", save).run(
        [Page()], [CAT, next_category], json.loads(json.dumps(history))
    )
    assert states == [("12106", 1, "products"), ("12106", 2, "error"), ("2", 1, "products")]


async def test_navigation_timeout_is_bounded(monkeypatch):
    page = Page()
    page.goto = AsyncMock(side_effect=p.BrowserTimeout("Timeout"))
    save = AsyncMock()
    monkeypatch.setattr(p.asyncio, "sleep", AsyncMock())
    await p.Crawl(p.Network(10), "Москва", save).run([page], [CAT], {})
    assert page.goto.await_count == 3
    assert all(call.kwargs["timeout"] == 10000 for call in page.goto.await_args_list)
    save.assert_awaited_once()
    _, checkpoint, products = save.await_args.args
    assert not products and checkpoint["state"] == "error" and "Таймаут" in checkpoint["error"]


async def test_temporary_error_retries_only_current_page(monkeypatch):
    class Unavailable(Page):
        async def goto(self, url, **kw):
            response = await super().goto(url, **kw)
            if self.number == 1 and self.opened.count(url) < 3:
                return SimpleNamespace(status=503, headers={})
            return response

    page = Unavailable()
    observed = AsyncMock(side_effect=[screen(), screen(cards=[card(2, 2)], pagination="")])
    monkeypatch.setattr(p, "observe", observed)
    monkeypatch.setattr(p.asyncio, "sleep", AsyncMock())
    save = AsyncMock()
    await p.Crawl(p.Network(10), "Москва", save).run([page], [CAT], {})
    assert page.opened == [CAT.url, *([CAT.url + "?p=1"] * 3)]
    assert [call.args[1] for call in observed.await_args_list] == [10, 6]
    assert [call.args[1]["number"] for call in save.await_args_list] == [1, 2]


async def test_grid_cleanup_checks_owner_and_retries(monkeypatch):
    from uuid import uuid4

    job, token = uuid4(), uuid4()
    name = f"petrovich:{job.hex}:{token.hex}"
    slots = [{"session": None}]
    for ident, owner in (("ours", name), ("other", "other"), ("invalid", "petrovich:broken")):
        slots.append({"session": {"sessionId": ident, "capabilities": {"se:name": owner}}})
    refused = True
    paths = []

    def handle(request):
        if request.method == "GET":
            assert request.url.path == "/status"
            return httpx.Response(200, json={"value": {"nodes": [{"slots": slots}]}})
        paths.append(request.url.path)
        return httpx.Response(503 if refused else 200)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        p.httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(handle))
    )
    store = SimpleNamespace(orphaned=AsyncMock(side_effect=[False, True, True]))
    adapter = p.Petrovich(store, "http://grid.example", 10, "Москва", "")
    await adapter.cleanup()
    store.orphaned.assert_awaited_once_with(job, token)
    assert paths == []
    with pytest.raises(httpx.HTTPStatusError):
        await adapter.cleanup()
    refused = False
    await adapter.cleanup()
    assert paths == ["/session/ours", "/session/ours"]


async def test_artifacts_belong_to_expired_lease(tmp_path, monkeypatch):
    from uuid import uuid4

    job, token = uuid4(), uuid4()
    monkeypatch.setattr(p.tempfile, "gettempdir", lambda: str(tmp_path))
    owned = p.artifact_path(f"petrovich:{job.hex}:{token.hex}")
    owned.mkdir()
    (owned / "test.txt").write_text("ok", encoding="utf-8")
    foreign = tmp_path / "petrovich-other-test"
    foreign.mkdir()

    client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"value": {"nodes": []}}))
    monkeypatch.setattr(p.httpx, "AsyncClient", lambda **kw: client(**kw, transport=transport))
    store = SimpleNamespace(orphaned=AsyncMock(side_effect=[False, True]))
    adapter = p.Petrovich(store, "http://grid.example", 10, "Москва", "")
    await adapter.cleanup()
    assert owned.is_dir()
    store.orphaned.assert_awaited_once_with(job, token)
    await adapter.cleanup()
    assert not owned.exists() and foreign.is_dir()
