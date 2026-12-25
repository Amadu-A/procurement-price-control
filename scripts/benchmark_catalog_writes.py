# scripts/benchmark_catalog_writes.py
"""Только для одноразовой локальной копии каталога. Имитирует запись партий и десять операторов."""

import argparse
import asyncio
import json
import time
from collections import Counter
from contextlib import AsyncExitStack
from pathlib import Path
from uuid import UUID

import httpx
from sqlalchemy import event, text

from app.domain.characteristics import Dictionary, install
from app.infrastructure.database.connection import database
from app.main import create_app
from app.settings import Settings


async def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=UUID, required=True)
    parser.add_argument("--terms", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument(
        "--baseline", action="store_true", help="Сравнить старую версию без публикации"
    )
    args = parser.parse_args()
    settings = Settings()
    if (settings.postgres_host, settings.postgres_db, settings.postgres_user) != (
        "127.0.0.1",
        "perf",
        "perf",
    ):
        raise RuntimeError("Нужна одноразовая база perf")
    engine = database(settings)
    async with engine.connect() as conn:
        if await conn.scalar(text("select current_setting('ppc.disposable',true)")) != "benchmark":
            raise RuntimeError("На копии отсутствует метка тестового окружения")
        ids = list(
            await conn.scalars(
                text("""
            SELECT id FROM supplier_offers WHERE source_id=:id AND is_available_in_source
             AND current_version_id IS NOT NULL ORDER BY id LIMIT 40
        """),
                dict(id=args.source),
            )
        )
        if len(ids) != 40:
            raise RuntimeError("В серии недостаточно предложений")
        middle = await conn.scalar(text("select products/100 from catalog_sizes where scope='all'"))
    install(Dictionary.from_snapshot(json.loads(args.terms.read_text(encoding="utf-8"))))
    cards = json.loads(args.config.read_text(encoding="utf-8"))["cards"]
    apps = [create_app(settings) for _ in range(2)]
    workers = [database(settings) for _ in range(2)]
    metrics = Counter()

    def queries(conn, cur, stmt, *_):
        metrics["sql"] += 1
        if "lag(" in stmt or "jsonb_object_agg" in stmt or "catalog_members" in stmt:
            metrics["web_aggregate"] += 1

    for app in apps:
        event.listen(app.state.container.engine.sync_engine, "before_cursor_execute", queries)

    clock = time.monotonic
    start = clock()

    def report(kind, **details):
        print(json.dumps(dict(t=round(clock() - start, 3), kind=kind, **details)), flush=True)

    async def writer():
        async def batch(available):
            t = clock()
            async with engine.begin() as conn:
                await conn.execute(
                    text("""
                    UPDATE supplier_offers SET is_available_in_source=:flag
                    WHERE id=ANY(CAST(:ids AS uuid[]))
                """),
                    dict(flag=available, ids=ids),
                )
            report("write", ms=round(1000 * (clock() - t), 2), active=available)

        await asyncio.sleep(65)
        try:
            for i in range(70):
                due = start + 65 + 1.5 * i
                await asyncio.sleep(max(0, due - clock()))
                await batch(i % 2 == 1)
        finally:
            await batch(True)

    async def ticker():
        if args.baseline:
            return
        from app.infrastructure.database import catalog_stats

        for n in range(4):
            await asyncio.sleep(max(0, start + 60.2 * n - clock()))
            t = clock()
            results = await asyncio.gather(*(catalog_stats.publish(w, 60) for w in workers))
            report("tick", outcome=results, ms=round(1000 * (clock() - t), 2))
            if results.count("published") + results.count("unchanged") != 1:
                raise RuntimeError(results)

    async def sample():
        while clock() - start < 185:
            async with engine.connect() as conn:
                values = (
                    (
                        await conn.execute(
                            text("""
                    SELECT numbackends,blks_read,blks_hit,temp_bytes,
                    (SELECT revision FROM catalog_cache_revision) revision
                    FROM pg_stat_database WHERE datname=current_database()
                """)
                        )
                    )
                    .mappings()
                    .one()
                )
            report("load", cpu=time.process_time(), **dict(values), **metrics)
            t = clock()
            await asyncio.sleep(1)
            report("loop", ms=round((clock() - t - 1) * 1000, 1))

    async def operator(index, client):
        await asyncio.sleep(index / 10)
        n = index
        while clock() - start < 185:
            step = n % 6
            label = ("near", "drawer", "deep", "deep", "drawer", "multi")[step]
            url = {
                "drawer": "/catalog/products/" + cards[(n // 2 + index) % len(cards)] + "/drawer",
                "near": "/?p=" + str(1 + n % 11),
                "multi": "/?multi_supplier=1&p=" + str(1 + n % 3),
                "deep": "/?p=" + str(middle + step),
            }[label]
            t = clock()
            r = await client.get(url)
            report(label, user=index, ms=round(1000 * (clock() - t), 2), status=r.status_code)
            r.raise_for_status()
            n += 1
            await asyncio.sleep(1.45)

    try:
        async with AsyncExitStack() as stack:
            clients = [
                await stack.enter_async_context(
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
                    )
                )
                for app in apps
            ]
            async with asyncio.TaskGroup() as group:
                for i in range(10):
                    group.create_task(operator(i, clients[i % 2]))
                for task in (sample, ticker, writer):
                    group.create_task(task())
        report("end", **metrics)
        if not args.baseline and metrics["web_aggregate"]:
            raise RuntimeError("Полный агрегат из HTTP")
    finally:
        for db in [engine, *workers, *(a.state.container.engine for a in apps)]:
            await db.dispose()


if __name__ == "__main__":
    asyncio.run(run())
