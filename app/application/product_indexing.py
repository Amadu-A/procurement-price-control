# app/application/product_indexing.py
"""Возобновляемое построение поисковых коллекций и доставка изменений каталога."""

import asyncio
from datetime import UTC, datetime
from time import monotonic

from app.application.index_validation import validate_page, validate_written
from app.application.specification_name_matching import SearchUnavailable
from app.application.timing import timed

_STAGES = {
    "scan": "Индексация товаров",
    "sync": "Синхронизация",
    "catchup": "Доставка изменений",
    "verify": "Проверка перед переключением",
    "publish": "Публикация индекса",
    "post": "Проверка рабочего индекса",
    "drain": "Проверка доставки изменений",
}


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
    async def batch(self, collection, ids, dimension, *, identity=None, confirm=False):
        cards = await self.catalog.cards(ids)
        previous = await self.vectors.fingerprints(collection, ids)
        missing = [key for key in previous if key not in cards]
        if missing:
            await self.vectors.remove(collection, missing)
        modified = [c for k, c in cards.items() if previous.get(k) != c["fingerprint"]]
        n = self.s.spec_embedding_batch

        async def send(group):
            texts = [index_text(c) for c in group]
            vectors = (
                await self.models.embed_checked(texts, identity)
                if identity
                else await self.models.embed(texts)
            )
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
        if confirm:
            await validate_written(self.vectors, collection, ids, cards.values(), dimension)
        return len(modified)

    async def control(self, target: str, identity: dict) -> int:
        """Живой поиск непосредственно по проверяемой коллекции до смены алиаса."""
        count = await self.vectors.count(target)
        queries = ["шаровой кран для воды", "силовой кабель с медными жилами"]
        probes = await self.models.embed_checked(queries, identity)
        pages = await self.vectors.search(target, probes, 3)
        if len(pages) != len(queries) or any(bool(page) != bool(count) for page in pages):
            raise SearchUnavailable("Контрольный поиск не подтвердил доступность индекса")
        return count

    async def _deliver(self, target, identity, progress, generation=None, *, active=False):
        changes = await self.catalog.changes(self.s.spec_index_batch, generation)
        if not changes:
            return False
        ids = [str(key) for key, _ in changes]
        if active and target != await self.vectors.alias_target(self.vectors.alias):
            raise SearchUnavailable("Смена активной коллекции перед записью")
        embedded = await self.batch(target, ids, identity["size"], identity=identity, confirm=True)
        await self.catalog.acknowledge(changes, generation)
        if progress["mode"] == "sync":
            progress["processed"] += len(ids)
            progress["embedded"] += embedded
        else:
            prefix = "active" if active else "replayed"
            progress[prefix] = progress.get(prefix, 0) + len(ids)
            progress[prefix + "_embedded"] = progress.get(prefix + "_embedded", 0) + embedded
        return True

    async def _scan(self, job, p, identity):
        sample = p["mode"] == "sample"
        limit = job["parameters"].get("limit") if sample else None
        seeds = set(job["parameters"].get("sample_ids", ())) if sample else set()
        if seeds and not p.get("sample_seeded"):
            fresh = list(await self.catalog.cards(seeds))[:limit]
            p.update(sample_seeded=True)
        else:
            n = self.s.spec_index_batch
            if limit:
                n = min(n, limit - p["processed"])
            ids = await self.catalog.page(p.get("cursor"), n) if n > 0 else []
            if not ids:
                return False
            fresh = [k for k in ids if k not in seeds]
            p["cursor"] = ids[-1]
        if fresh:
            p["embedded"] += await self.batch(
                p["collection"], fresh, identity["size"], identity=identity
            )
            p["processed"] += len(fresh)
        return True

    async def _check(self, p, generation, *, post):
        field = "post_verified" if post else "verified"
        cursor, count = await validate_page(
            self.catalog,
            self.vectors,
            p["collection"],
            generation,
            p["dimension"],
            p.get("check_cursor"),
            self.s.spec_index_batch,
        )
        p[field] = p.get(field, 0) + count
        p["check_cursor"] = cursor
        if not cursor:
            p["phase"] = "drain" if post else "publish"

    async def _publish(self, target, generation, p):
        # И при неопределённом исходе предыдущего переключения сначала читаем алиас.
        current = await self.vectors.alias_target(self.vectors.alias)
        if current != target:
            if current != p["previous"]:
                raise SearchUnavailable("Изменился исходный индекс перед публикацией")
            identity = await self.models.identity()
            await self.vectors.verify(target, identity)
            p["control_count"] = await self.control(target, identity)
        if not await self.catalog.publish_if_complete(
            self.vectors, target, self.vectors.alias, generation
        ):
            p["barrier_retries"] = p.get("barrier_retries", 0) + 1
            await asyncio.sleep(0.25)
            return
        if await self.vectors.alias_target(self.vectors.alias) != target:
            raise SearchUnavailable("Активный индекс после публикации не подтверждён")
        p.update(phase="post", switched_at=datetime.now(UTC).isoformat())

    @timed
    async def execute(self, job):
        async with self.catalog.index_writer():
            await self._slice(job)

    async def _slice(self, job):
        start = monotonic()
        p = dict(job["progress"])
        elapsed = p.get("seconds", 0)
        mode = job["parameters"]["mode"]
        if mode not in {"sync", "sample", "full"} or (
            mode == "full" and any(job["parameters"].get(k) for k in ("limit", "sample_ids"))
        ):
            raise ValueError("Неверные параметры сборки индекса")
        alias = self.vectors.alias
        active = await self.vectors.alias_target(alias)
        generation = job["id"]
        target = active if mode == "sync" else alias + "_" + generation.hex
        if not target:
            raise SearchUnavailable("Полный индекс ещё не построен")
        if p.get("collection", target) != target:
            raise SearchUnavailable("С момента приостановки изменилась цель индексации")
        identity = await self.models.identity()
        if mode == "full":
            build = await self.catalog.start_build(generation, target, active)
            p.update(previous=build["previous"], initial_pending=build["pending"])
        if mode == "sync" or p.get("collection") or p.get("cursor") or active == target:
            await self.vectors.verify(target, identity)
        else:
            await self.vectors.ensure(target, identity)
        if mode == "sync" and await self.vectors.alias_target(alias) != target:
            raise SearchUnavailable("Перед синхронизацией изменился активный индекс")
        if not p.get("total"):
            total, pending = await self.catalog.totals()
            p["total"] = (
                pending if mode == "sync" else min(total, job["parameters"].get("limit") or total)
            )
        p.setdefault("phase", "sync" if mode == "sync" else "scan")
        p.setdefault("processed", 0)
        p.setdefault("embedded", 0)
        p.update(collection=target, mode=mode, dimension=identity["size"])
        if mode == "full" and active == target and p["phase"] not in {"publish", "post", "drain"}:
            raise SearchUnavailable("Алиас указывает на незавершённую сборку")
        if mode == "full" and p["phase"] in {"post", "drain"} and active != target:
            raise SearchUnavailable("После переключения изменился рабочий индекс")
        previous_ok = None
        while True:
            phase = p["phase"]
            if mode == "full" and phase not in {"publish", "drain"}:
                # Только этот писатель меняет обе коллекции. Недоступность прежней
                # не снимает её очередь и не мешает проходу новой.
                if active and previous_ok is not False and await self.catalog.changes(1):
                    try:
                        if previous_ok is None:
                            await self.vectors.verify(active, identity)
                            previous_ok = True
                            p.pop("active_error", None)
                        await self._deliver(active, identity, p, active=True)
                    except SearchUnavailable as exc:
                        if active == target:
                            raise
                        previous_ok = False
                        p["active_error"] = str(exc)
            if phase == "sync":
                if not await self._deliver(target, identity, p, active=True):
                    break
            elif phase == "scan":
                if not await self._scan(job, p, identity):
                    if mode == "sample":
                        if await self.vectors.count(target) != p["processed"]:
                            raise ValueError("Не подтверждена полнота тестовой коллекции")
                        await self.vectors.switch(alias + "_sample", target)
                        break
                    p["phase"] = "catchup"
            elif phase in {"verify", "post"}:
                await self._check(p, generation, post=phase == "post")
            elif phase in {"catchup", "publish", "drain"}:
                already = phase == "publish" and await self.vectors.alias_target(alias) == target
                if already or not await self._deliver(target, identity, p, generation):
                    if phase == "catchup":
                        p["phase"] = "verify"
                    elif phase == "publish":
                        await self._publish(target, generation, p)
                        if p["phase"] == "post":
                            active, previous_ok = target, True
                    elif not await self._deliver(target, identity, p, active=True):
                        if not await self.catalog.changes(1, generation):
                            await self.vectors.verify(target, await self.models.identity())
                            await self.control(target, identity)
                            break
            else:
                raise ValueError("Неизвестный этап индексирования")
            p.update(stage=_STAGES[p["phase"]], seconds=round(elapsed + monotonic() - start, 3))
            await self.jobs.pulse(job, **p)
            if monotonic() - start >= self.s.spec_index_slice_seconds:
                await self.jobs.release(job)
                return
        p.update(
            stage="Завершено",
            phase="done",
            seconds=round(elapsed + monotonic() - start, 3),
            indexed=await self.vectors.count(target),
        )
        await self.jobs.finish(job, p)

    async def status(self):
        active, _ = await self.catalog.totals()
        queue = await self.catalog.queue_status()
        job = await self.jobs.latest_index()
        result = dict(
            active=active,
            pending=queue["pending"],
            indexed=0,
            complete=False,
            state="Индекс ещё не построен",
            job=job["progress"] if job else None,
            job_status=job["status"] if job else None,
            last_error=await self.jobs.last_index_error(),
            last_sync=None,
            oldest_pending_at=queue["oldest_at"],
            oldest_pending_id=queue["oldest_id"],
            pending_seconds=queue["age_seconds"],
            collection=None,
            qdrant_available=False,
            embedding_available=False,
            compatible=False,
            mode="local",
            reason=None,
        )
        errors = []
        try:
            target, full = await self.vectors.current()
            if target:
                result.update(collection=target, indexed=await self.vectors.count(target))
                if full:
                    result["last_sync"] = await self.jobs.last_sync(target)
                else:
                    errors.append("Доступна только тестовая выборка")
            else:
                errors.append(result["state"])
            result["qdrant_available"] = True
        except SearchUnavailable as exc:
            errors.append(str(exc))
        try:
            identity = await self.models.identity()
            result["embedding_available"] = True
            if not errors:
                await self.vectors.verify(target, identity)
                result.update(
                    compatible=True,
                    complete=True,
                    mode="semantic",
                    state="Полный индекс" if not queue["pending"] else "Ожидает синхронизации",
                )
        except SearchUnavailable as exc:
            errors.append(str(exc))
        if errors:
            result.update(state=" · ".join(errors), reason=" · ".join(errors))
        result["checked_at"] = datetime.now(UTC).isoformat()
        return result
