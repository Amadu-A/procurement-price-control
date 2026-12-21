# scripts/check_petrovich_moscow.py
"""Сверка сокета или только четырёх разделов. Нет доступа к очереди, БД или публикации."""

import argparse
import asyncio
import json
from pathlib import Path
from time import monotonic

from app.infrastructure.sources import petrovich as p
from app.infrastructure.sources.petrovich_host import CONTROL, SOCKET

REPORT = Path(".tmp/reports/petrovich-production")


async def ready(path, revision, idle=False):
    reader, writer = await asyncio.open_unix_connection(path)
    try:
        result = await p.BrowserChannel(reader, writer, p.Network(5)).request(
            action="ready", version=p.VERSION
        )
        if idle:
            if not result.get("ready") or result.get("busy") is not False:
                raise SystemExit("Браузер занят или не готов")
            return
        meta, _ = p.registry()
        if not result.get("ready") or result["registry"] != meta["sha256"]:
            raise p.Stop("Ошибка готовности браузера")
        if revision and result.get("revision") != revision:
            raise p.Stop("Ожидание нового обработчика")
        print(json.dumps(result))
    finally:
        writer.close()
        await writer.wait_closed()


async def sample(path):
    start = monotonic()
    REPORT.mkdir(exist_ok=True, parents=True)
    guard = REPORT / "sample-started"
    guard.touch(exist_ok=False)
    network = p.Network(30)
    network.owner = "control"
    meta, registry = p.registry()
    categories = [c for key in CONTROL for c in registry if c.external_id == key]
    if len(categories) != 4 or meta["categories"] != 2775:
        raise p.Stop("Контрольный реестр не подтверждён")
    records = []
    trace = {"pages": [], "evidence": [], "registry": meta["sha256"]}
    last = start

    async def save(key, entry, items):
        nonlocal last
        if key not in CONTROL:
            raise p.Stop("Неизвестный раздел")
        elapsed = monotonic() - last
        last = monotonic()
        trace["pages"].append(dict(entry, seconds=round(elapsed, 3)))
        records.extend(items)
        print(key, entry["number"], entry["state"], entry.get("total"), len(items), flush=True)

    class Probe(p.BrowserChannel):
        async def request(self, **params):
            if params.get("action") == "page" and params.get("category") not in CONTROL:
                raise p.Stop("Раздел вне проверки")
            result = await super().request(**params)
            trace["evidence"].extend(result.get("evidence", []))
            return result

    try:
        async with p.tabs(path, network) as tabs:
            trace["home_seconds"] = round(monotonic() - start, 3)
            last = monotonic()
            page = Probe(tabs[0].reader, tabs[0].writer, network)
            await p.Crawl(network, "Москва", save).run([page], categories, {})
            if any(row["state"] == "error" for row in trace["pages"]):
                raise p.Stop("Контрольная категория не завершена")
        trace["status"] = "ok"
    except p.SourceAccessError as error:
        trace.update(status="stopped", reason=str(error), http=error.http_status)
        raise
    finally:
        trace.update(seconds=round(monotonic() - start, 3), network=dict(network.report))
        for filename, content in (("live.json", trace), ("sample.json", records)):
            (REPORT / filename).write_text(
                json.dumps(content, ensure_ascii=False, indent=2), encoding="utf-8"
            )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--socket", type=Path, default=SOCKET)
    cli.add_argument("--revision")
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument("--four-sections", action="store_true")
    mode.add_argument("--idle", action="store_true")
    args = cli.parse_args()
    asyncio.run(
        sample(args.socket) if args.four_sections else ready(args.socket, args.revision, args.idle)
    )
