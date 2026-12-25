# app/infrastructure/database/vi_sync.py
"""Короткие аренды одного запроса ВИ с независимым от загрузки XML курсором."""

import asyncio
import hashlib
import json
import socket
from datetime import UTC, datetime
from time import monotonic
from uuid import uuid4

from sqlalchemy import select, text

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.application.vi_branches import page_end
from app.application.vi_products import RejectedSearch, distinct
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.schema import price_lists
from app.infrastructure.database.vi_adaptive import (
    ADAPTIVE,
    adaptive_signature,
    expand,
    last_plan,
    start_adaptive,
)
from app.infrastructure.database.vi_plan import VERSION, restore_plan, seed, signature
from app.infrastructure.database.vi_progress import (
    finish_index,
    footprint,
    phase,
    progress,
)
from app.infrastructure.database.vi_publish import publish_page, rollback
from app.infrastructure.database.vi_queue import (
    OPEN,
    announce,
    close_standby,
    register,
    source_for,
)
from app.infrastructure.database.vi_roots import (
    ROOT_VERSION,
    approved,
    return_leaves,
    root_signature,
    start_roots,
)

# Рабочий домен ВИ фиксирован. Краткая потеря DNS на хосте возможна даже
# с EAI_NONAME. При каждом повторе заново применяются проверка адреса и TLS.
_BACKOFF = (5, 30, 120, 600, 1800)


def retry_delay(exc, attempts: int) -> float | None:
    if not isinstance(exc, SourceAccessError) or attempts >= len(_BACKOFF):
        return None
    dns = exc.http_status is None and isinstance(exc.__cause__, socket.gaierror)
    if not (exc.temporary or dns):
        return None
    return max(_BACKOFF[attempts], exc.retry_after)


def page_digest(page):
    return hashlib.sha256("|".join(sorted(str(r["sku"]) for r in page)).encode()).hexdigest()


class ProductSync:
    def __init__(self, store, client, settings):
        self.engine = store.jobs.engine
        self.publisher = store.publisher
        self.storage = store.storage
        self.client = client
        self.settings = settings

    async def command(
        self, sid, action, *, skus=(), first=None, boundary=None, cycle_id=None, matrix=None
    ):
        async with self.engine.begin() as conn:
            if action == "status":
                return await self.report(conn, sid, cycle_id)
            if action == "rollback":
                return await rollback(conn, sid, cycle_id, skus)
            source = await source_for(conn, sid)
            if skus:
                raise Conflict(
                    "Уточняйте цену вручную в карточке. --sku доступен только для отката"
                )
            if action == "start":
                if boundary is not None and boundary < 1:
                    raise Conflict("Число страниц должно быть положительным")
                cycle = await register(conn, source, boundary=boundary)
                return dict(cycle=cycle)
            status = {
                "pause": "paused",
                "cancel": "cancelled",
                "resume": "queued",
                "replan": "paused",
                "restore-plan": "paused",
                "roots": "paused",
                "adaptive": "paused",
                "return-leaves": "paused",
            }[action]
            row = (
                (
                    await conn.execute(
                        text(f"""SELECT * FROM vi_cycles WHERE source_id=:sid
                AND status IN {OPEN} FOR UPDATE"""),
                        dict(sid=sid),
                    )
                )
                .mappings()
                .one_or_none()
            )
            if not row and action == "return-leaves" and cycle_id:
                previous = (
                    (
                        await conn.execute(
                            text("""SELECT * FROM vi_cycles c WHERE c.id=:cid AND c.source_id=:sid
                    AND c.status='partial' AND c.stats->>'mode'='adaptive' AND c.revision=:rev
                    AND EXISTS(SELECT FROM price_lists p WHERE p.id=c.snapshot AND p.is_current)
                    AND NOT EXISTS(SELECT FROM vi_cycles WHERE source_id=:sid AND created_at>c.created_at)
                    FOR UPDATE"""),
                            dict(cid=cycle_id, sid=sid, rev=source["revision"]),
                        )
                    )
                    .mappings()
                    .first()
                )
                if previous:
                    return await return_leaves(conn, previous, previous["stats"], pause=True)
            if not row:
                raise Conflict("Нет незаконченного дополнения")
            if cycle_id and row["id"] != cycle_id:
                raise Conflict("Указанный цикл ВИ уже не является активным")
            roots = row["stats"].get("mode") in ("roots", "adaptive")
            if action in ("replan", "restore-plan", "roots", "adaptive", "return-leaves"):
                if (
                    row["status"] != "paused"
                    or row["token"]
                    or row["id"] != cycle_id
                    or row["revision"] != source["revision"]
                ):
                    raise Conflict("Укажите приостановленный цикл текущего источника")
                if action == "adaptive" and not roots:
                    return await start_adaptive(
                        conn, row, self.storage, self.settings.vi_products_page_size, matrix
                    )
                if action == "roots" and not roots:
                    return await start_roots(
                        conn, row, self.storage, self.settings.vi_products_page_size
                    )
                if roots or action == "return-leaves":
                    if action != "return-leaves" or not roots:
                        raise Conflict("Укажите соответствующий тип приостановленного плана")
                    return await self.cancel_roots(conn, row)
                stats = (
                    await seed(conn, row, self.storage, self.settings.vi_products_page_size, first)
                    if action == "replan"
                    else await restore_plan(conn, row)
                )
                row = dict(row, stats=stats)
            if action == "cancel" and roots:
                if row["token"]:
                    raise Conflict("Сначала приостановите корневую проверку на границе страницы")
                return await self.cancel_roots(conn, row)
            if action == "pause" and row["token"] and row["lease_until"] > datetime.now(UTC):
                await conn.execute(
                    text("""UPDATE vi_cycles SET boundary=:n WHERE id=:id"""),
                    dict(id=row["id"], n=row["stats"].get("pages", 0) + 1),
                )
                return dict(cycle=row["id"], status="pausing")
            if action == "resume" and row["status"] not in ("failed", "paused"):
                return dict(cycle=row["id"], status=row["status"])
            if action == "resume" and row["stats"].get("consecutive_rejections"):
                row["stats"]["consecutive_rejections"] = 0
            if action == "resume" and row["stats"].get("version") in (
                VERSION,
                ROOT_VERSION,
                ADAPTIVE,
            ):
                await conn.execute(
                    text("""UPDATE vi_queries SET attempts=0 WHERE plan_id=:cid
                     AND cycle_id IS DISTINCT FROM plan_id AND attempts>0"""),
                    dict(cid=row["id"]),
                )
            if action == "resume" and self.settings.vi_products_sync_enabled:
                await conn.execute(
                    text("UPDATE vi_cycles SET manual=false WHERE id=:id"), dict(id=row["id"])
                )
            await conn.execute(
                text("""UPDATE vi_cycles SET status=:status,token=NULL,lease_until=NULL,
                stats=CAST(:stats AS jsonb),error=NULL,next_try=clock_timestamp(),boundary=:boundary,
                finished_at=CASE WHEN :status='cancelled' THEN now() END WHERE id=:id"""),
                dict(
                    status=status, id=row["id"], boundary=boundary, stats=json.dumps(row["stats"])
                ),
            )
            await announce(conn, row, status, row["stats"])
            return dict(cycle=row["id"], status=status)

    @staticmethod
    async def cancel_roots(conn, row):
        await conn.execute(
            text("""UPDATE vi_cycles SET status='cancelled',finished_at=clock_timestamp()
            WHERE id=:cid"""),
            dict(cid=row["id"]),
        )
        await announce(conn, row, "cancelled", row["stats"])
        return await return_leaves(conn, row, row["stats"], pause=True)

    async def reject(self, conn, cycle, task, status, stats, *, reason=None):
        """Отказ на конкретном offset не удаляет подтверждённый префикс."""
        reason = reason or (f"http_{status}" if status else "invalid_format")
        await conn.execute(
            text("""UPDATE vi_queries SET cycle_id=:cid,attempts=0,outcome=:reason,
             checked_at=clock_timestamp() WHERE source_id=:sid AND key=:key AND plan_id=:cid"""),
            dict(cid=cycle["id"], sid=cycle["source_id"], key=task["key"], reason=reason),
        )
        stats["rejected"] += 1
        stats["consecutive_rejections"] = stats.get("consecutive_rejections", 0) + 1
        stats["last_rejected"] = dict(
            term=task["term"], direction=task["direction"], position=task["position"], http=status
        )
        progress(stats, task, reason, self.settings.vi_openapi_interval_seconds)

    async def report(self, conn, sid, cycle_id=None):
        row = (
            (
                await conn.execute(
                    text(f"""SELECT * FROM vi_cycles WHERE source_id=:sid
                AND (CAST(:cid AS uuid) IS NULL OR id=:cid)
                ORDER BY (status IN {OPEN}) DESC,coalesce(finished_at,created_at) DESC LIMIT 1"""),
                    dict(sid=sid, cid=cycle_id),
                )
            )
            .mappings()
            .first()
        )
        if not row:
            return dict(status="idle")
        result = dict(row)
        result.pop("token", None)
        result["groups"] = [
            dict(r)
            for r in (
                await conn.execute(
                    text("""
          SELECT origin,direction,signature,count(*) total,count(*) FILTER(WHERE cycle_id=:cid) processed,
          count(*) FILTER(WHERE cycle_id IS DISTINCT FROM plan_id) pending,sum(requests) pages
          FROM vi_queries WHERE plan_id=:cid GROUP BY origin,direction,signature ORDER BY min(priority)
          """),
                    dict(sid=sid, cid=row["id"]),
                )
            ).mappings()
        ]
        result.update(await footprint(conn, row["id"]))
        elapsed = ((row["finished_at"] or datetime.now(UTC)) - row["created_at"]).total_seconds()
        result["elapsed_seconds"] = round(elapsed) + (row["stats"].get("xml_seconds") or 0)
        return result

    async def claim(self):
        async with self.engine.begin() as conn:
            row = (
                (
                    await conn.execute(
                        text("""SELECT * FROM vi_cycles c
                WHERE (manual OR :enabled) AND status IN ('queued','running')
                AND next_try<=now() AND (lease_until IS NULL OR lease_until<now())
                AND NOT EXISTS(SELECT FROM processing_jobs WHERE source_id=c.source_id
                     AND status IN ('queued','running') AND kind IN ('refresh','offer_quote'))
                ORDER BY created_at LIMIT 1"""),
                        dict(enabled=self.settings.vi_products_sync_enabled),
                    )
                )
                .mappings()
                .first()
            )
            if not row:
                return None
            try:
                source = await source_for(conn, row["source_id"])
            except Conflict:
                source = None
            cycle = (
                (
                    await conn.execute(
                        text("""UPDATE vi_cycles SET status='running',token=:token,
                lease_until=clock_timestamp()+interval '240 seconds' WHERE id=:id
                AND status IN ('queued','running') AND (lease_until IS NULL OR lease_until<now())
                RETURNING *"""),
                        dict(id=row["id"], token=uuid4()),
                    )
                )
                .mappings()
                .first()
            )
            if not cycle:
                return None
            stats = cycle["stats"]
            if not source or source["revision"] != cycle["revision"]:
                await self.release(
                    conn, cycle, "failed", stats, "Профиль ВИ отключён или изменился"
                )
                return None
            if not stats.get("version"):
                try:
                    async with conn.begin_nested():
                        stats = await seed(
                            conn, cycle, self.storage, self.settings.vi_products_page_size
                        )
                        phase(stats, "План подготовлен")
                        size = self.settings.vi_products_page_size
                        recent = await last_plan(conn, cycle, size)
                        if (
                            recent
                            and recent["status"] == "succeeded"
                            and recent["stats"].get("decision") == "adaptive"
                        ):
                            try:
                                async with conn.begin_nested():
                                    await self.release(conn, cycle, "paused", stats)
                                    standby = dict(cycle, status="paused", token=None, stats=stats)
                                    await start_adaptive(
                                        conn, standby, self.storage, size, previous=recent
                                    )
                            except Exception as exc:
                                stats["adaptive_error"] = type(exc).__name__
                                await self.release(conn, cycle, "running", stats)
                            return None
                        if not recent and await approved(conn, cycle, size):
                            await self.release(conn, cycle, "paused", stats)
                            standby = dict(cycle, status="paused", token=None, stats=stats)
                            await start_roots(conn, standby, self.storage, size, weekly=True)
                            return None
                except Exception as exc:
                    await self.release(
                        conn,
                        cycle,
                        "failed",
                        cycle["stats"],
                        "Подготовка очереди ВИ · " + type(exc).__name__,
                    )
                    return None
                await self.release(conn, cycle, "running", stats)
                return None
            root = stats.get("mode") == "roots"
            adaptive = stats.get("mode") == "adaptive"
            sign = adaptive_signature if adaptive else root_signature if root else signature
            if stats.get("signature") != sign(self.settings.vi_products_page_size):
                await self.release(
                    conn,
                    cycle,
                    "failed",
                    stats,
                    "Параметры пагинации изменились. Проверьте конфигурацию",
                )
                return None
            task = (
                (
                    await conn.execute(
                        text("""SELECT * FROM vi_queries WHERE plan_id=:id AND cycle_id IS DISTINCT FROM plan_id
                ORDER BY priority,key LIMIT 1"""),
                        dict(sid=source["id"], id=cycle["id"]),
                    )
                )
                .mappings()
                .first()
            )
            if not task:
                try:
                    async with conn.begin_nested():
                        stats = json.loads(json.dumps(stats))
                        if (
                            adaptive
                            and not stats["expanded"]
                            and await expand(conn, cycle, stats, self.storage)
                        ):
                            await self.release(conn, cycle, "running", stats)
                            return None
                        status = await finish_index(conn, cycle, stats, self.storage)
                        await self.release(
                            conn, cycle, status, stats, delay=10 if status == "running" else 0
                        )
                        if root and status == "partial":
                            await return_leaves(conn, cycle, stats)
                        elif (root or adaptive) and status == "succeeded":
                            await close_standby(conn, stats)
                except Exception as exc:
                    await self.release(
                        conn,
                        cycle,
                        "partial" if adaptive else "failed",
                        cycle["stats"],
                        "Сверка плана ВИ · " + type(exc).__name__,
                    )
                    if adaptive:
                        await return_leaves(conn, cycle, cycle["stats"])
                return None
            if (
                (task["origin"] == "root") != root
                or (task["origin"] == "adaptive") != adaptive
                or task["signature"] != stats["signature"]
                or task["direction"] not in ("asc", "desc")
            ):
                await self.release(conn, cycle, "failed", stats, "Неверный режим плана ВИ")
                return None
            if (adaptive or root) and (
                task["position"] != task["requests"] * stats["page_size"]
                or len(task["pages"]) != task["requests"]
            ):
                await self.reject(conn, cycle, task, None, stats, reason="gap")
                await self.release(conn, cycle, "running", stats)
                return None
            params = dict(
                cid=cycle["id"],
                term=task["term"],
                pos=task["position"],
                side=task["direction"],
                sig=stats["signature"],
            )
            if adaptive:
                refusal = await conn.scalar(
                    text("""SELECT http FROM vi_probes WHERE cycle_id=:cid
                  AND term=:term AND direction=:side AND signature=:sig AND position=:pos AND http<>200"""),
                    params,
                )
                if refusal:
                    await self.reject(conn, cycle, task, refusal, stats)
                    await self.release(
                        conn,
                        cycle,
                        "failed" if stats["consecutive_rejections"] >= 3 else "running",
                        stats,
                    )
                    return None
            cached = (
                await conn.execute(
                    text("""SELECT payload,observed FROM vi_page_cache
                 WHERE cycle_id=:cid AND term=:term AND position=:pos AND direction=:side AND signature=:sig"""),
                    params,
                )
            ).first()
            trace = dict(
                term=task["term"],
                position=task["position"],
                direction=task["direction"],
                signature=stats["signature"],
            )
            return (
                dict(cycle),
                dict(source, _vi_cycle=cycle["id"], _vi_trace=trace),
                dict(task, saved=cached),
            )

    @staticmethod
    async def release(conn, cycle, status, stats, error=None, delay=0):
        res = await conn.execute(
            text("""UPDATE vi_cycles SET token=NULL,lease_until=NULL,status=:status,
            stats=CAST(:stats AS jsonb),error=:error,next_try=clock_timestamp()+:delay*interval '1 second',
            finished_at=CASE WHEN :status IN ('succeeded','partial') THEN clock_timestamp() END
            WHERE id=:id AND token=:token"""),
            dict(
                status=status,
                stats=json.dumps(stats),
                error=error,
                delay=float(delay),
                id=cycle["id"],
                token=cycle["token"],
            ),
        )
        if res.rowcount:
            await announce(conn, cycle, status, stats, error)

    async def fetch(self, cycle, source, task, limit):
        now = datetime.now(UTC)
        response = await asyncio.to_thread(
            self.client.search, source, task["term"], limit, task["position"], task["direction"]
        )
        page = response["products"]
        async with self.engine.begin() as conn:
            if not await self.owns(conn, cycle):
                return None
            await conn.execute(
                text("""INSERT INTO vi_page_cache(cycle_id,term,position,
                 observed,payload,signature,direction) VALUES(:cid,:term,:pos,:ts,CAST(:payload AS jsonb),:sig,:side)
                 ON CONFLICT(cycle_id,term,direction,signature,position) DO UPDATE SET payload=excluded.payload,
                 observed=excluded.observed WHERE excluded.observed>=vi_page_cache.observed"""),
                dict(
                    cid=cycle["id"],
                    term=task["term"],
                    pos=task["position"],
                    ts=now,
                    side=task["direction"],
                    sig=cycle["stats"]["signature"],
                    payload=json.dumps(page, ensure_ascii=False),
                ),
            )
        return page, now

    async def following(self, cycle, task, page, limit):
        """Разрешаем один ответ вперёд только для той же непрерывной выдачи."""
        if task["origin"] == "root" and not task["position"]:
            # Сначала по первой странице каждой фразы. Далее обычный конвейер по offset.
            return None
        if len(page) != limit or cycle["boundary"] or task["saved"]:
            return None
        try:
            distinct(page)
        except SourceFormatError:
            return None
        digest = page_digest(page)
        if digest in task["pages"]:
            return None
        pos = task["position"] + limit
        async with self.engine.connect() as conn:
            ready = await conn.scalar(
                text("""SELECT true FROM vi_cycles c WHERE c.id=:cid
                AND c.token=:token AND c.status='running' AND c.boundary IS NULL
                AND c.lease_until>clock_timestamp()+interval '100 seconds'
                AND NOT EXISTS(SELECT FROM processing_jobs WHERE source_id=c.source_id
                    AND status IN ('queued','running') AND kind IN ('refresh','offer_quote'))
                AND NOT EXISTS(SELECT FROM vi_page_cache WHERE cycle_id=c.id AND term=:term AND position=:pos AND direction=:side AND signature=:sig)
                AND NOT EXISTS(SELECT FROM vi_probes WHERE cycle_id=c.id AND term=:term AND position=:pos AND direction=:side AND signature=:sig)
                """),
                dict(
                    cid=cycle["id"],
                    token=cycle["token"],
                    term=task["term"],
                    pos=pos,
                    side=task["direction"],
                    sig=task["signature"],
                ),
            )
        if not ready:
            return None
        return dict(
            task,
            attempts=0,
            position=pos,
            requests=task["requests"] + 1,
            pages=[*task["pages"], digest],
            entered=monotonic(),
        )

    async def step(self, *, pipeline=False):
        entered = monotonic()
        batch = await self.claim()
        if not batch:
            return False
        cycle, source, task = batch
        task["entered"] = entered
        try:
            limit = self.settings.vi_products_page_size
            result = task["saved"] or await self.fetch(cycle, source, task, limit)
            while result:
                page, now = result
                following = await self.following(cycle, task, page, limit) if pipeline else None
                if not following:
                    await self.finish_page(cycle, source, task, page, limit, now)
                    break
                next_source = dict(
                    source,
                    _vi_trace=dict(
                        term=task["term"],
                        position=following["position"],
                        direction=task["direction"],
                        signature=task["signature"],
                    ),
                )
                # Аренда остаётся за этим worker. Полученный ответ сохраняется
                # отдельно, смещение меняет только транзакция публикации.
                state, result = await asyncio.gather(
                    self.finish_page(cycle, source, dict(task, ahead=True), page, limit, now),
                    self.fetch(cycle, next_source, following, limit),
                    return_exceptions=True,
                )
                if isinstance(state, BaseException):
                    raise state
                if state is None:
                    break
                cycle = dict(cycle, stats=state)
                task, source = following, next_source
                if isinstance(result, BaseException):
                    raise result
                if not result:
                    break
                async with self.engine.begin() as conn:
                    boundary = await conn.scalar(
                        text("""SELECT boundary FROM vi_cycles
                        WHERE id=:cid AND token=:token FOR UPDATE"""),
                        dict(cid=cycle["id"], token=cycle["token"]),
                    )
                    if boundary and state["pages"] >= boundary:
                        await self.release(conn, cycle, "paused", state)
                        break
                    if await conn.scalar(
                        text("""SELECT true FROM processing_jobs WHERE source_id=:sid
                            AND status IN ('queued','running') AND kind IN ('refresh','offer_quote') LIMIT 1"""),
                        dict(sid=cycle["source_id"]),
                    ):
                        await self.release(conn, cycle, "running", state)
                        break
        except (SourceAccessError, SourceFormatError) as exc:
            await self.fail(cycle, task, exc)
        except Exception as exc:
            await self.fail(
                cycle,
                task,
                SourceFormatError("Сбой публикации ВИ · " + type(exc).__name__),
                technical=True,
            )
            raise
        return True

    async def fail(self, cycle, task, exc, *, technical=False):
        async with self.engine.begin() as conn:
            if not await self.owns(conn, cycle):
                return
            delay = retry_delay(exc, task["attempts"])
            n = task["attempts"] + 1
            stats = cycle["stats"].copy()
            stats["errors"] = stats.get("errors", 0) + 1
            stats["last"] = dict(
                term=task["term"],
                position=task["position"],
                direction=task["direction"],
                result="error",
            )
            stats.update(await footprint(conn, cycle["id"]))
            if technical and stats.get("mode") == "adaptive":
                # Повтор из сохранённого буфера при локальном сбое. Отказ поставщика сюда не попадает.
                if n >= 3:
                    stats["decision"] = "leaves"
                    await self.release(conn, cycle, "partial", stats, str(exc))
                    await return_leaves(conn, cycle, stats)
                    return
                delay = _BACKOFF[n - 1]
            if isinstance(exc, RejectedSearch) or (
                isinstance(exc, SourceFormatError) and exc.http_status == 200
            ):
                if stats.get("consecutive_rejections", 0) < 2:
                    await self.reject(
                        conn,
                        cycle,
                        task,
                        exc.http_status if isinstance(exc, RejectedSearch) else None,
                        stats,
                    )
                    await self.release(conn, cycle, "running", stats)
                    return
                # И третий отклонённый параметр фиксируется, его нельзя посылать при resume.
                await self.reject(
                    conn,
                    cycle,
                    task,
                    exc.http_status if isinstance(exc, RejectedSearch) else None,
                    stats,
                )
                await self.release(
                    conn,
                    cycle,
                    "failed",
                    stats,
                    f"Три отказа products подряд · HTTP {exc.http_status}",
                )
                return
            await conn.execute(
                text("""UPDATE vi_queries SET attempts=:n,outcome='error'
                    WHERE source_id=:sid AND key=:key"""),
                dict(n=n, sid=cycle["source_id"], key=task["key"]),
            )
            await self.release(
                conn,
                cycle,
                "running" if delay is not None else "failed",
                stats,
                str(exc),
                delay or 0,
            )

    @staticmethod
    async def owns(conn, cycle):
        return await conn.scalar(
            text("""SELECT true FROM vi_cycles WHERE id=:id AND token=:token
            AND status='running' AND lease_until>clock_timestamp() FOR UPDATE"""),
            dict(id=cycle["id"], token=cycle["token"]),
        )

    async def finish_page(self, cycle, source, task, page, limit, observed):
        sid = source["id"]
        started = monotonic()
        try:
            unique = distinct(page)
        except SourceFormatError as exc:
            raise SourceFormatError(str(exc), 200) from None
        skus = [str(item["sku"]) for item in page]
        digest = page_digest(page)
        repeated = digest in task["pages"] and len(page) == limit
        term = task["term"]
        offset = task["position"] + len(page)
        info = cycle["stats"]
        gap = info.get("probes", {}).get(term, {}).get("gaps", {}).get(task["direction"])
        outcome = page_end(task["position"], len(page), limit, repeated, info.get("edge"), gap)
        if task["origin"] == "root" and not page and offset and offset % 1000 == 0:
            # Видимая выдача закончилась ровно на круглой границе. Это не
            # доказательство полноты ветви и не повод прекращать полную страницу.
            outcome = "round_boundary"
        conflicts = {k: [r for r in page if str(r["sku"]) == k] for k, v in unique.items() if not v}
        parsed = monotonic()
        async with self.engine.begin() as conn:
            await catalog_lock(conn)
            current = await source_for(conn, sid)
            if not await self.owns(conn, cycle):
                return
            if current["revision"] != cycle["revision"] or not await conn.scalar(
                select(price_lists.c.id).where(
                    price_lists.c.id == cycle["snapshot"], price_lists.c.is_current
                )
            ):
                raise Conflict("Изменился принятый XML")
            stats = json.loads(json.dumps(cycle["stats"]))
            stats["consecutive_rejections"] = 0
            stats["rows"] = stats.get("rows", 0) + len(page)
            if outcome == "round_boundary":
                stats["truncated"] = stats.get("truncated", 0) + 1
            if task.get("saved"):
                stats["cached_pages"] = stats.get("cached_pages", 0) + 1
            if not repeated:
                counts = await publish_page(
                    conn,
                    self.publisher,
                    current,
                    cycle["id"],
                    term,
                    unique,
                    observed,
                    conflicts=conflicts,
                    adaptive=task["origin"] == "adaptive",
                )
                stats["duplicates"] = stats.get("duplicates", 0) + len(page) - len(unique)
            else:
                counts = {"duplicates": len(page), "repeated": 1}
            for k, v in counts.items():
                stats[k] = stats.get(k, 0) + v
            stats["pages"] += 1
            stats["last"] = dict(
                group=task["origin"],
                direction=task["direction"],
                term=term,
                position=task["position"],
                result=outcome or "next",
                count=len(page),
            )
            progress(
                stats,
                task,
                outcome,
                self.settings.vi_openapi_interval_seconds,
                None if task.get("saved") else observed,
            )
            if stats["pages"] % 50 == 0 or "requests" not in stats or outcome:
                stats.update(await footprint(conn, cycle["id"]))
            elif not task.get("saved"):
                stats["requests"] += 1
                stats["leaf_http"] += 1
            await conn.execute(
                text("""UPDATE vi_queries SET position=:offset,pages=:pages,
                priority=CASE WHEN origin='root' THEN 1 ELSE priority END,
                attempts=0,outcome=:outcome,checked_at=clock_timestamp(),requests=requests+1,cycle_id=:cid
                WHERE source_id=:sid AND key=:key"""),
                dict(
                    offset=task["position"] if outcome else offset,
                    pages=[] if outcome else [*task["pages"], digest],
                    outcome=outcome,
                    cid=cycle["id"] if outcome else None,
                    sid=sid,
                    key=task["key"],
                ),
            )
            trace = source.get("_vi_trace", {})
            service = max(
                0,
                round(1000 * (started - task.get("entered", started)))
                - trace.get("wait_ms", 0)
                - trace.get("network_ms", 0),
            )
            ctx = dict(
                cid=cycle["id"],
                term=term,
                pos=task["position"],
                side=task["direction"],
                sig=task["signature"],
            )
            await conn.execute(
                text("""DELETE FROM vi_page_cache WHERE cycle_id=:cid
                  AND term=:term AND position=:pos AND direction=:side AND signature=:sig"""),
                ctx,
            )
            await conn.execute(
                text("""INSERT INTO vi_pages(cycle_id,term,position,raw_count,origin,
                observed,digest,skus,branches,conflicts,parse_ms,write_ms,service_ms,direction,signature)
                VALUES(:cid,:term,:pos,:n,:origin,:ts,:digest,:skus,CAST(:paths AS jsonb),
                CAST(:disputes AS jsonb),:parse,:write,:service,:side,:sig)"""),
                dict(
                    ctx,
                    n=len(page),
                    origin="cache" if task.get("saved") else "http",
                    ts=observed,
                    digest=digest,
                    skus=skus,
                    paths=json.dumps(
                        [r.get("breadcrumbs") or [] for r in page], ensure_ascii=False
                    ),
                    disputes=json.dumps(conflicts, ensure_ascii=False) if conflicts else None,
                    parse=round((parsed - started) * 1000) + trace.get("decode_ms", 0),
                    write=round((monotonic() - parsed) * 1000),
                    service=service,
                ),
            )
            if task["origin"] == "adaptive":
                stats["write_ms"] = stats.get("write_ms", 0) + round((monotonic() - started) * 1000)
                if page and task["position"] == stats.get("edge"):
                    stats.update(edge=None, behavior_changed=True)
            if task.get("ahead"):
                await conn.execute(
                    text("""UPDATE vi_cycles SET stats=CAST(:data AS jsonb),
                    lease_until=clock_timestamp()+interval '240 seconds',error=NULL
                    WHERE id=:id AND token=:token"""),
                    dict(data=json.dumps(stats), id=cycle["id"], token=cycle["token"]),
                )
                await announce(conn, cycle, "running", stats)
                return stats
            boundary = await conn.scalar(text("SELECT boundary FROM vi_cycles WHERE id=:cid"), ctx)
            pause = boundary and stats["pages"] >= boundary
            await self.release(conn, cycle, "paused" if pause else "running", stats)
