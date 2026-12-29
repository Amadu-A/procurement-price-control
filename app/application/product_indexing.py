# app/application/product_indexing.py
"""Возобновляемое построение поисковых коллекций и доставка изменений каталога."""

import asyncio
from time import monotonic

from app.application.specification_name_matching import SearchUnavailable
from app.application.timing import timed


def index_text(card):
    values = [
        card["name"],
        card.get("brand"),
        card.get("manufacturer"),
        card.get("mpn"),
        card.get("model"),
        card.get("technical_characteristics"),
        card.get("size"),
        card.get("series"),
        card.get("variant"),
        card.get("execution"),
        card.get("kit"),
        card.get("characteristic_text"),
        *card.get("articles", []),
        *card.get("names", []),
    ]
    return " ".join(dict.fromkeys(str(v) for v in values if v))[:6400]


class ProductIndexing:
    def __init__(self, catalog, jobs, models, vectors, settings):
        self.catalog, self.jobs, self.models, self.vectors, self.s = (
            catalog,
            jobs,
            models,
            vectors,
            settings,
        )

    @timed
    async def batch(self, collection, ids, dimension):
        cards = await self.catalog.cards(ids)
        previous = await self.vectors.fingerprints(collection, ids)
        missing = [key for key in previous if key not in cards]
        if missing:
            await self.vectors.remove(collection, missing)
        modified = [c for k, c in cards.items() if previous.get(k) != c["fingerprint"]]
        n = self.s.spec_embedding_batch

        async def send(group):
            vectors = await self.models.embed([index_text(c) for c in group])
            if any(len(v) != dimension for v in vectors):
                raise ValueError("Размерность Embedding изменилась во время индексации")
            await self.vectors.upsert(
                collection,
                [
                    {"id": c["product_id"], "vector": v, "payload": c}
                    for c, v in zip(group, vectors, strict=True)
                ],
            )

        width = n * self.s.spec_search_concurrency
        for i in range(0, len(modified), width):
            await asyncio.gather(
                *(send(modified[j : j + n]) for j in range(i, min(len(modified), i + width), n))
            )
        return len(modified)

    @timed
    async def execute(self, job):
        p = dict(job["progress"])
        mode = job["parameters"]["mode"]
        alias = self.vectors.alias
        target = alias + "_" + job["id"].hex
        if mode == "sync":
            target = await self.vectors.alias_target(alias)
            if not target:
                raise ValueError("Полный индекс ещё не построен")
        identity = await self.models.identity()
        dimension = identity["size"]
        if mode == "sync":
            await self.vectors.verify(target, identity)
        else:
            await self.vectors.ensure(target, identity)
        active, pending = await self.catalog.totals()
        limit = job["parameters"].get("limit")
        p.update(
            collection=target,
            mode=mode,
            dimension=dimension,
            total=min(active, limit) if limit else pending if mode == "sync" else active,
            stage="Индексация товаров",
        )
        start = monotonic()
        elapsed = p.get("seconds", 0)
        if mode != "sync" and not p.get("scanned"):
            sample_ids = set(job["parameters"].get("sample_ids", ()))
            if sample_ids and not p.get("sample_seeded"):
                controls = list(await self.catalog.cards(sample_ids))
                if controls:
                    p["embedded"] = p.get("embedded", 0) + await self.batch(
                        target, controls, dimension
                    )
                p.update(sample_seeded=True, processed=p["processed"] + len(controls))
                await self.jobs.pulse(job, **p)
            while True:
                remaining = (limit - p["processed"]) if limit else self.s.spec_index_batch
                ids = (
                    await self.catalog.page(
                        p.get("cursor"), min(self.s.spec_index_batch, remaining)
                    )
                    if remaining > 0
                    else []
                )
                if not ids:
                    break
                fresh = [i for i in ids if i not in sample_ids]
                if fresh:
                    p["embedded"] = p.get("embedded", 0) + await self.batch(
                        target, fresh, dimension
                    )
                p.update(
                    cursor=ids[-1],
                    processed=p["processed"] + len(fresh),
                    seconds=round(elapsed + monotonic() - start, 3),
                )
                await self.jobs.pulse(job, **p)
                if monotonic() - start >= self.s.spec_index_slice_seconds:
                    await self.jobs.release(job)
                    return
            p["scanned"] = True
        if mode == "sample":
            if await self.vectors.count(target) != p["processed"]:
                raise ValueError("Не подтверждена полнота тестовой коллекции")
            await self.vectors.switch(alias + "_sample", target)
        else:
            old = await self.vectors.alias_target(alias)
            if mode == "sync" and old != target:
                raise SearchUnavailable("Перед синхронизацией изменился активный индекс")
            while True:
                changes = await self.catalog.changes(self.s.spec_index_batch)
                if not changes:
                    if mode == "sync" or await self.catalog.publish_if_complete(
                        self.vectors, target, alias
                    ):
                        break
                    continue
                ids = [str(v[0]) for v in changes]
                if old and old != target:
                    await self.batch(old, ids, dimension)
                p["embedded"] = p.get("embedded", 0) + await self.batch(target, ids, dimension)
                await self.catalog.acknowledge(changes)
                if mode == "sync":
                    p["processed"] += len(ids)
                p.update(stage="Сверка изменений", seconds=round(elapsed + monotonic() - start, 3))
                await self.jobs.pulse(job, **p)
                if monotonic() - start >= self.s.spec_index_slice_seconds:
                    await self.jobs.release(job)
                    return
        p.update(
            stage="Завершено",
            seconds=round(elapsed + monotonic() - start, 3),
            indexed=await self.vectors.count(target),
        )
        await self.jobs.finish(job, p)

    async def status(self):
        active, pending = await self.catalog.totals()
        job = await self.jobs.latest_index()
        result = dict(
            active=active,
            pending=pending,
            indexed=0,
            complete=False,
            state="Индекс ещё не построен",
            job=job["progress"] if job else None,
            job_status=job["status"] if job else None,
            last_error=job["error"] if job else None,
            last_sync=await self.jobs.last_sync(),
        )
        try:
            target, complete = await self.vectors.current()
            if target:
                result.update(
                    indexed=await self.vectors.count(target),
                    complete=complete,
                    state="Полный индекс" if complete else "Неполный тестовый индекс",
                )
        except SearchUnavailable as exc:
            result["state"] = str(exc)
        return result
