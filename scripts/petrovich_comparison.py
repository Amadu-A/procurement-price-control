# scripts/petrovich_comparison.py
"""Сравнение A и B в одном изолированном Chrome без публикации или повторов при отказе."""

import asyncio
import json
from datetime import UTC, datetime
from time import monotonic
from urllib.parse import quote

from playwright.sync_api import sync_playwright

from app.infrastructure.sources import petrovich as p
from app.infrastructure.sources import petrovich_host as host
from app.infrastructure.sources import petrovich_mcp as mcp

# Точный запрос из протокола владельца. У оригинального инструмента другой набор параметров.
SEARCH = (
    "https://api.petrovich.ru/catalog/v5/search-d?q="
    + quote(p.mcp.QUERY)
    + "&city_code=msk&limit=3&sort=relevance"
)
FETCH = """async url => {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 35000);
    try {
        const response = await fetch(url, {credentials: 'include', redirect: 'error', signal:controller.signal});
        if (response.status !== 200 || !response.body) return {status: response.status};
        const stream = response.body.getReader();
        let size = 0;
        const decoder = new TextDecoder();
        let text = '';
        while (true) {
            const {done, value} = await stream.read();
            if (done) break;
            size += value.byteLength;
            if (size > 4000000) {controller.abort(); return {status:599};}
            text += decoder.decode(value,{stream:true});
        }
        return {status:response.status,body:text+decoder.decode()};
    } finally {clearTimeout(timeout);}
}"""


def isolated(client, expected):
    if (
        client.version != host.CHROME_VERSION
        or len(client.contexts) != 1
        or len(client.contexts[0].pages) != 1
        or client.contexts[0].pages[0].url != expected
    ):
        raise p.Stop("Ожидалась единственная выделенная вкладка проверки")
    return client.contexts[0].pages[0]


def manual(page, watch, step, record):
    """События сети читаются с начала навигации. До ожидания в DOM не обращаемся."""
    target = []

    def receive(response):
        if response.url == SEARCH and response.request.method == "GET":
            target.append(response.status)
        watch.response(response)
        if response.request.resource_type == "document":
            record.setdefault("documents", []).append(response.status)

    page.on("response", receive)
    page.context.on("page", lambda _: watch.stop("Посторонняя вкладка"))
    try:
        page.goto(p.MOSCOW, wait_until="load", timeout=30000)
        watch.check()
        page.wait_for_timeout(10000 if step == "search" else 15000)
        watch.check()
        if watch.pending:
            raise watch.pending
        if watch.network.main_status != 200 or page.url != p.MOSCOW:
            raise p.Stop("Не подтверждён московский документ")
        record["title_moscow"] = "москв" in page.title().casefold()
        state = page.evaluate(host._HOME)
        watch.check()
        record.update(state)
        if state["blocked"]:
            raise watch.network.page_denial("Проверка доступа при ручной пробе")
        if not state["city"] or not record["title_moscow"]:
            raise p.Stop("Не подтверждена Москва")
        if step != "first" and not state["started"]:
            raise p.Stop("Сессия ещё не открылась")
        if step == "search":
            record["requested"] = True
            reply = page.evaluate(FETCH, SEARCH)
            watch.check()
            record["status"] = reply["status"]
            if reply["status"] != 200 or target != [200]:
                raise p.Stop("Нет единственного свежего ответа поиска", reply["status"])
            body = json.loads(reply["body"])
            p.mcp.region(body)
            record["state"] = body.get("state", {}).get("code")
            p.mcp.require(record["state"] == 20001, "Не подтверждён успешный ответ поиска")
            data = body.get("data")
            p.mcp.region(data)
            rows = data.get("products")
            p.mcp.require(isinstance(rows, list) and 0 < len(rows) <= 3, "Нет выдачи поиска")
            record["codes"] = [p.mcp.code(row.get("code")) for row in rows]
            for row in rows:
                p.mcp.region(row)
            watch.check()
    finally:
        watch.check()


def reconnect(port, network, step, record):
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=15000)
        page = isolated(browser, "about:blank" if step == "first" else p.MOSCOW)
        manual(page, host.Watch(page, network), step, record)


async def compare(trace):
    import fcntl

    network = p.Network(30)
    with host.GENERATION.with_name("petrovich-deploy.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        host.access_check(network)
        mcp.sdk_modules()
        try:
            async with host.chrome_process() as (port, path, _):
                for step in ("first", "session", "search"):
                    record = {"step": step, "requested": False}
                    trace["A"].append(record)
                    started = monotonic()
                    try:
                        await asyncio.to_thread(reconnect, port, network, step, record)
                    finally:
                        record["seconds"] = round(monotonic() - started, 3)
                async with host.async_playwright() as pw:
                    client = await pw.chromium.connect_over_cdp(
                        f"ws://127.0.0.1:{port}{path}", timeout=15000
                    )
                    page = isolated(client, p.MOSCOW)
                    watch = host.Watch(page, network)
                    watch.confirmed = network.main_status == 200 and trace["A"][-1]["started"]
                    page.on("response", watch.response)
                    await watch.ready()
                    async with mcp.catalog(watch) as catalog:
                        for code in (None, *p.mcp.CONTROL_CODES):
                            record = {"operation": code or "petrovich_search"}
                            trace["B"].append(record)
                            result = await catalog.call(code)
                            record.update(status=catalog.binding.status, state=20001, cached=False)
                            if code:
                                data = result["item"]
                                record.update(
                                    code=data["code"],
                                    pairs=len(data["param"]),
                                    retail=data["retail"],
                                )
                            else:
                                record["codes"] = result["found"]
                    await watch.ready()
        except Exception as exc:
            error = network.stopped or exc
            if isinstance(error, p.Stop):
                host.remember(error)
                trace["stop"] = error.details()
            raise error from None
        finally:
            trace["network"] = dict(network.report)


async def run(folder):
    trace = {"utc": datetime.now(UTC).isoformat(), "A": [], "B": [], "region": "msk"}
    try:
        await compare(trace)
        trace["result"] = "verified"
    except Exception as exc:
        trace["result"] = "stopped"
        trace["error"] = type(exc).__name__
        raise SystemExit(
            str(exc)
            if isinstance(exc, (p.SourceAccessError, p.SourceFormatError))
            else "Ошибка отдельной пробы Петровича"
        ) from None
    finally:
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        target = folder / f"ab-{datetime.now(UTC):%Y%m%dT%H%M%S%f}.json"
        target.write_text(json.dumps(trace, ensure_ascii=False, indent=2), encoding="utf-8")
        print(trace["result"], target)
