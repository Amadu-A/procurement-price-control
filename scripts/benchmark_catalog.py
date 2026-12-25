# scripts/benchmark_catalog.py
"""Серия GET по публичной выдаче. Сохраняет только метрики, без прайсов и cookies."""

import argparse
import asyncio
import json
import math
import random
import time
from pathlib import Path
from uuid import uuid4

import httpx
from sqlalchemy import text

from app.infrastructure.database.connection import database
from app.settings import Settings

STATE = """select revision,coalesce((select (stats->>'pages')::bigint from vi_cycles where status='running' order by created_at desc limit 1),0) from catalog_cache_revision"""


def summary(rows):
    for key in dict.fromkeys(r["test"] for r in rows):
        batch = [r for r in rows if r["test"] == key]
        v = sorted(r["ms"] for r in batch)
        print(
            key,
            len(v),
            *(v[math.ceil(q * len(v)) - 1] for q in (0.5, 0.95, 1)),
            sum(r["http"] != 200 for r in batch),
            flush=True,
        )


async def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--url", required=True)
    p.add_argument("--config", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--repeat", type=int, default=30, choices=range(1, 61))
    args = p.parse_args()
    cfg = json.loads(args.config.read_text(encoding="utf-8-sig"))
    rows = []
    engine = database(Settings())
    rng = random.Random(921)
    async with (
        engine.connect() as conn,
        httpx.AsyncClient(base_url=args.url, trust_env=False, timeout=70) as client,
    ):

        async def revision():
            r = list((await conn.execute(text(STATE))).one())
            await conn.rollback()
            return r

        async def one(group, route="/", **params):
            await asyncio.sleep(0.2)
            uid = uuid4().hex
            before = await revision()
            start = time.perf_counter()
            code = length = 0
            data = None
            first = 0
            compressed = False
            try:
                async with client.stream(
                    "GET", route, params=params, headers={"X-Request-ID": uid}
                ) as r:
                    first = round((time.perf_counter() - start) * 1000, 1)
                    await r.aread()
                    elapsed = round((time.perf_counter() - start) * 1000, 1)
                    length = r.num_bytes_downloaded
                    code = r.status_code
                    compressed = bool(r.headers.get("content-encoding"))
                    if code == 200 and route.startswith("/api/"):
                        data = r.json()
            except httpx.HTTPError:
                elapsed = round((time.perf_counter() - start) * 1000, 1)
            rec = dict(
                test=group,
                request=uid,
                at=round(time.time(), 3),
                page=params.get("p", params.get("page")),
                before=before,
                after=await revision(),
                ms=elapsed,
                first=first,
                bytes=length,
                http=code,
                encoded=compressed,
            )
            rows.append(rec)
            with args.out.open("a", encoding="utf-8") as fp:
                fp.write(json.dumps(rec) + "\n")
            return data

        data = await one("first", "/api/v1/products")
        last = max(1, math.ceil(data["total"] / 50))
        ids = cfg["cards"][:]
        for step in range(math.ceil(args.repeat / 10)):
            for j in range(10):
                i = step * 10 + j
                await one("html", p=[1, 2, 3, 2, 1, 10, 9, 10, 11, 10][j])
                page = await one("api", "/api/v1/products", page=1 + (i % 10))
                if page and page["items"]:
                    ids.append(str(rng.choice(page["items"])["id"]))
                if i >= args.repeat - 1:
                    break
            if i >= args.repeat - 1:
                break
        for i, key in enumerate(ids[: args.repeat + len(cfg["cards"])]):
            drawer = "/catalog/products/" + key + "/drawer"
            await one("drawer", drawer)
            if i < len(cfg["cards"]):
                await one("direct", product=key)
                offers = await one("offers", "/api/v1/products/" + key + "/offers")
                if offers:
                    await one("history", "/api/v1/offers/" + offers[0]["id"] + "/history")
        for i in range(args.repeat):
            await one("multi", multi_supplier=1, p=1 + i % 3)
            keys = list(cfg["filters"])
            name = keys[i % len(keys)]
            await one("filter-" + name, p=1, **cfg["filters"][name])
        for i in range(args.repeat):
            page = [
                100,
                1000,
                last // 2,
                last // 2 + 1,
                last,
                last - 1,
                last - 2,
                last // 2 - 1,
                1001,
                999,
            ][i % 10]
            await one("deep" if page > 1000 else "medium", p=page)
        for i in range(args.repeat):
            await one("adjacent", p=last // 2 + min(i, args.repeat - i))
    await engine.dispose()
    summary(rows)


if __name__ == "__main__":
    asyncio.run(main())
