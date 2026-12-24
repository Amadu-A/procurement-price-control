# app/infrastructure/database/vi_sync.py
"""Короткие аренды одного запроса ВИ с независимым от загрузки XML курсором."""

import asyncio
import hashlib
import json
import socket
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import select, text

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.application.vi_products import MAX_OFFSET, RejectedSearch, distinct
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.schema import price_lists
from app.infrastructure.database.vi_plan import breadcrumbs, covered, seed, settle
from app.infrastructure.database.vi_progress import (
    finish_index,
    footprint,
    mark_unconfirmed,
    phase,
    progress,
)
from app.infrastructure.database.vi_publish import publish_page, rollback
from app.infrastructure.database.vi_queue import (
    OPEN,
    announce,
    register,
    signal,
    source_for,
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


class ProductSync:
    def __init__(self, store, client, settings):
        self.engine = store.jobs.engine
        self.publisher = store.publisher
        self.storage = store.storage
        self.client = client
        self.settings = settings

    async def command(self, sid, action, *, skus=(), searches=(), boundary=None, cycle_id=None):
        async with self.engine.begin() as conn:
            if action == "status":
                return await self.report(conn, sid)
            if action == "rollback":
                return await rollback(conn, sid, cycle_id, skus)
            source = await source_for(conn, sid)
            if action == "start":
                if boundary is not None and boundary < 1:
                    raise Conflict("Число страниц должно быть положительным")
                cycle = await register(conn, source, boundary=boundary)
                await signal(conn, sid, cycle, skus, "control")
                await signal(conn, sid, cycle, searches, "discovery")
                return dict(cycle=cycle)
            status = {"pause": "paused", "cancel": "cancelled", "resume": "queued"}[action]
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
            if not row:
                raise Conflict("Нет незаконченного дополнения")
            if action == "resume" and row["status"] not in ("failed", "paused"):
                return dict(cycle=row["id"], status=row["status"])
            if action == "resume" and row["status"] == "failed":
                await self.recover_rejection(conn, row)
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

    async def recover_rejection(self, conn, cycle):
        """Перенос отказа предыдущей версии при возобновлении без повторного HTTP."""
        for code in (400, 422):
            if cycle["error"] == str(RejectedSearch(code)):
                task = (
                    (
                        await conn.execute(
                            text("""SELECT * FROM vi_queries WHERE plan_id=:cid
                           AND cycle_id IS DISTINCT FROM plan_id AND outcome='error'
                           AND attempts>0 ORDER BY priority,key LIMIT 2"""),
                            dict(cid=cycle["id"]),
                        )
                    )
                    .mappings()
                    .all()
                )
                if len(task) == 1:
                    await self.reject(conn, cycle, task[0], code, cycle["stats"])

    async def reject(self, conn, cycle, task, status, stats):
        """Сохраняем неполное покрытие отдельно от успешного конца выдачи."""
        await conn.execute(
            text("""UPDATE vi_queries SET cycle_id=:cid,position=0,pages='{}',carry=false,
              attempts=0,outcome=:reason,checked_at=clock_timestamp()
              WHERE source_id=:sid AND key=:key AND plan_id=:cid"""),
            dict(cid=cycle["id"], sid=cycle["source_id"], key=task["key"], reason=f"http_{status}"),
        )
        stats["rejected"] = stats.get("rejected", 0) + 1
        stats["consecutive_rejections"] = stats.get("consecutive_rejections", 0) + 1
        stats["last_rejected"] = dict(term=task["term"], position=task["position"], http=status)
        if task["origin"] == "category":
            stats["section_pages"] = stats.get("section_pages", 0) + len(task["pages"])
        progress(stats, task["origin"], True, self.settings.vi_openapi_interval_seconds)

    async def report(self, conn, sid):
        row = (
            (
                await conn.execute(
                    text("""SELECT * FROM vi_cycles WHERE source_id=:sid
                ORDER BY created_at DESC LIMIT 1"""),
                    dict(sid=sid),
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
          SELECT origin,count(*) total,count(*) FILTER(WHERE cycle_id=:cid) processed,
          count(*) FILTER(WHERE cycle_id IS DISTINCT FROM plan_id) pending,sum(requests) pages
          FROM vi_queries WHERE plan_id=:cid GROUP BY origin ORDER BY min(priority)
          """),
                    dict(sid=sid, cid=row["id"]),
                )
            ).mappings()
        ]
        result.update(await footprint(conn, row["id"]))
        elapsed = ((row["finished_at"] or datetime.now(UTC)) - row["created_at"]).total_seconds()
        result["elapsed_seconds"] = round(elapsed) + (row["stats"].get("xml_seconds") or 0)
        rate = max(
            self.settings.vi_openapi_interval_seconds, row["stats"].get("seconds_per_page", 0)
        )
        for group in result["groups"]:
            depth = row["stats"].get("depth", 1) if group["origin"] == "category" else 1
            base = group["pending"] * rate / 3600
            group["estimate_hours"] = round(base * depth, 2)
            if group["origin"] == "category":
                group["estimate_range_hours"] = [
                    round(base * max(1, depth * 0.5), 2),
                    round(base * depth * 2, 2),
                ]
                group["basis"] = "Глубина по XML и завершённым разделам, страниц на запрос"
                group["pages_per_section"] = depth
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
            if not stats.get("weekly"):
                try:
                    async with conn.begin_nested():
                        stats = await seed(conn, cycle, self.storage)
                        xml = await conn.execute(
                            text("""SELECT p.summary->>'product_rows' n,
                            extract(epoch FROM j.finished_at-j.started_at) seconds
                            FROM price_lists p LEFT JOIN processing_jobs j ON j.id=:jid WHERE p.id=:snap"""),
                            dict(jid=cycle["parent"], snap=cycle["snapshot"]),
                        )
                        info = xml.one()
                        stats.update(
                            xml_rows=int(info.n or 0),
                            xml_seconds=int(info.seconds or 0),
                            page_size=self.settings.vi_products_page_size,
                        )
                        phase(stats, "План подготовлен")
                except Exception as exc:
                    await self.release(
                        conn,
                        cycle,
                        "failed",
                        stats,
                        "Подготовка очереди ВИ · " + type(exc).__name__,
                    )
                    return None
                await self.release(conn, cycle, "running", stats)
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
                status = await finish_index(conn, cycle, stats)
                await self.release(
                    conn, cycle, status, stats, delay=10 if status == "running" else 0
                )
                return None
            if stats["done"].get(task["origin"], 0) >= stats["planned"].get(task["origin"], 0):
                stats["planned"][task["origin"]] = stats["done"].get(
                    task["origin"], 0
                ) + await conn.scalar(
                    text("""SELECT count(*) FROM vi_queries WHERE plan_id=:cid
                        AND origin=:origin AND cycle_id IS DISTINCT FROM plan_id"""),
                    dict(cid=cycle["id"], origin=task["origin"]),
                )
                cycle = dict(cycle, stats=stats)
            if await covered(conn, cycle, task):
                await conn.execute(
                    text("""UPDATE vi_queries SET cycle_id=:id,outcome='already_checked',
                     attempts=0,position=0,pages='{}',checked_at=clock_timestamp(),carry=false
                     WHERE source_id=:sid AND key=:key"""),
                    dict(id=cycle["id"], sid=source["id"], key=task["key"]),
                )
                stats["saved_requests"] = stats.get("saved_requests", 0) + 1
                if task["origin"] == "article" and task["term"].isdigit():
                    stats["numeric_saved"] = stats.get("numeric_saved", 0) + 1
                progress(stats, task["origin"], True, self.settings.vi_openapi_interval_seconds)
                await self.release(conn, cycle, "running", stats)
                return False
            if task["priority"] == 0:
                cached = (
                    await conn.execute(
                        text("""SELECT payload,observed FROM vi_page_cache
                 WHERE cycle_id=:cid AND term=:term AND position=:pos"""),
                        dict(cid=cycle["id"], term=task["term"], pos=task["position"]),
                    )
                ).first()
                if cached:
                    task = dict(task, saved=cached)
            return dict(cycle), dict(source, _vi_cycle=cycle["id"]), dict(task)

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

    async def step(self):
        batch = await self.claim()
        if batch is False:
            return True
        if not batch:
            return False
        cycle, source, task = batch
        try:
            now = datetime.now(UTC)
            limit = self.settings.vi_products_page_size
            if task.get("saved"):
                page, now = task["saved"]
            else:
                response = await asyncio.to_thread(
                    self.client.search, source, task["term"], limit, task["position"]
                )
                page = response["products"]
            await self.finish_page(cycle, source, task, page, limit, now)
        except (SourceAccessError, SourceFormatError) as exc:
            await self.fail(cycle, task, exc)
        except Exception as exc:
            await self.fail(
                cycle, task, SourceFormatError("Сбой публикации ВИ · " + type(exc).__name__)
            )
            raise
        return True

    async def fail(self, cycle, task, exc):
        async with self.engine.begin() as conn:
            if not await self.owns(conn, cycle):
                return
            delay = retry_delay(exc, task["attempts"])
            n = task["attempts"] + 1
            stats = cycle["stats"].copy()
            stats["errors"] = stats.get("errors", 0) + 1
            if delay is None:
                await mark_unconfirmed(conn, cycle, task, datetime.now(UTC))
            stats.update(await footprint(conn, cycle["id"]))
            if isinstance(exc, RejectedSearch):
                if stats.get("consecutive_rejections", 0) < 2:
                    await self.reject(conn, cycle, task, exc.http_status, stats)
                    await self.release(conn, cycle, "running", stats)
                    return
                # Серия отказов может означать изменение контракта для всех запросов.
                exc = SourceAccessError(f"Три отказа products подряд · HTTP {exc.http_status}")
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
        unique = distinct(page)
        digest = hashlib.sha256("|".join(sorted(unique)).encode()).hexdigest()
        repeated = digest in task["pages"]
        exact = task["origin"] in ("control", "lost", "extra", "history")
        term = task["term"]
        found = unique if not exact or term in unique else {}
        offset = task["position"] + len(page)
        complete = len(page) < limit or (exact and term in unique)
        outcome = "checked" if found else "no_exact" if exact else "empty"
        if repeated or (not complete and offset >= MAX_OFFSET):
            outcome = "repeated" if repeated else "truncated"
            complete = True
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
            stats = dict(cycle["stats"])
            origin = task["origin"]
            stats["consecutive_rejections"] = 0
            stats["rows"] = stats.get("rows", 0) + len(page)
            if task.get("saved"):
                await conn.execute(
                    text("""DELETE FROM vi_page_cache WHERE cycle_id=:cid
                  AND term=:term AND position=:pos"""),
                    dict(cid=cycle["id"], term=term, pos=task["position"]),
                )
                stats["cached_pages"] = stats.get("cached_pages", 0) + 1
            if not repeated:
                if new := await breadcrumbs(conn, cycle, page):
                    stats["planned"]["category"] = stats["planned"].get("category", 0) + new
                counts = await publish_page(
                    conn, self.publisher, current, cycle["id"], term, unique, observed
                )
                stats["duplicates"] = stats.get("duplicates", 0) + len(page) - len(unique)
            else:
                counts = {"duplicates": len(page)}
            if counts:
                for k, v in counts.items():
                    stats[k] = stats.get(k, 0) + v
            if origin == "category":
                # Сверяем весь накопленный остаток при переходе со старого плана и
                # на границе этапа. Для остальных страниц достаточно ключей выдачи.
                last = complete and stats["done"].get(origin, 0) + 1 == stats["planned"][origin]
                prior = not stats.get("settling") and stats["pages"] > 0
                await settle(conn, cycle, stats, None if last or prior else unique)
                stats["settling"] = True
            if complete:
                if exact and not found:
                    await conn.execute(
                        text("""INSERT INTO vi_results(cycle_id,sku,term,observed_at,outcome)
                       VALUES (:id,:term,:term,:observed,:outcome) ON CONFLICT DO NOTHING"""),
                        dict(id=cycle["id"], term=term, observed=observed, outcome=outcome),
                    )
                if exact:
                    stale = await mark_unconfirmed(conn, cycle, task, observed)
                    stats["needs_confirmation"] = stats.get("needs_confirmation", 0) + stale
                if origin == "category":
                    stats["section_pages"] = stats.get("section_pages", 0) + len(task["pages"]) + 1
                if origin == "article" and term.isdigit():
                    stats["numeric_done"] = stats.get("numeric_done", 0) + 1
                if outcome != "checked":
                    stats[outcome] = stats.get(outcome, 0) + 1
            stats["pages"] += 1
            stats["last"] = {
                "group": task["origin"],
                "position": task["position"],
                "result": outcome,
                "count": len(page),
            }
            progress(
                stats,
                origin,
                complete,
                self.settings.vi_openapi_interval_seconds,
                None if task.get("saved") else observed,
            )
            if stats["pages"] % 50 == 0 or "requests" not in stats:
                stats.update(await footprint(conn, cycle["id"]))
            elif not task.get("saved"):
                stats["requests"] += 1
            await conn.execute(
                text("""UPDATE vi_queries SET position=:offset,pages=:pages,attempts=0,outcome=:outcome,
                checked_at=clock_timestamp(),carry=false,requests=requests+1,cycle_id=:cid
                WHERE source_id=:sid AND key=:key"""),
                dict(
                    offset=0 if complete else offset,
                    pages=[] if complete else [*task["pages"], digest],
                    outcome=outcome,
                    cid=cycle["id"] if complete else None,
                    sid=sid,
                    key=task["key"],
                ),
            )
            pause = cycle["boundary"] and stats["pages"] >= cycle["boundary"]
            await self.release(conn, cycle, "paused" if pause else "running", stats)
