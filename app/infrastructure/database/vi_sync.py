# app/infrastructure/database/vi_sync.py
"""Короткие аренды одного запроса ВИ с независимым от загрузки XML курсором."""

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import select, text

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.application.vi_products import MAX_OFFSET, distinct
from app.infrastructure.database.characteristics import refresh_products
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.schema import price_lists
from app.infrastructure.database.vi_publish import publish_page, rollback
from app.infrastructure.database.vi_queue import (
    OPEN,
    announce,
    register,
    seed,
    signal,
    source_for,
)


class ProductSync:
    def __init__(self, store, client, settings):
        self.engine = store.jobs.engine
        self.publisher = store.publisher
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
                await signal(conn, sid, skus, "control")
                await signal(conn, sid, searches, "discovery")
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
            if action == "resume" and self.settings.vi_products_sync_enabled:
                await conn.execute(
                    text("UPDATE vi_cycles SET manual=false WHERE id=:id"), dict(id=row["id"])
                )
            if action == "resume" and row["status"] not in ("failed", "paused"):
                return dict(cycle=row["id"], status=row["status"])
            await conn.execute(
                text("""UPDATE vi_cycles SET status=:status,token=NULL,lease_until=NULL,
                error=NULL,next_try=clock_timestamp(),boundary=:boundary,
                finished_at=CASE WHEN :status='cancelled' THEN now() END WHERE id=:id"""),
                dict(status=status, id=row["id"], boundary=boundary),
            )
            await announce(conn, row, status, row["stats"])
            return dict(cycle=row["id"], status=status)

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
          count(*) FILTER(WHERE due<=now()) pending,min(due) next_due
          FROM vi_queries WHERE source_id=:sid GROUP BY origin ORDER BY min(priority)
          """),
                    dict(sid=sid, cid=row["id"]),
                )
            ).mappings()
        ]
        result.update(
            dict(
                (
                    await conn.execute(
                        text("""SELECT count(*) requests, max(n) peak_rpm
          FROM (SELECT count(*) OVER(ORDER BY started RANGE BETWEEN interval '60 seconds'
                    PRECEDING AND CURRENT ROW) n FROM vi_requests WHERE cycle_id=:id) a"""),
                        dict(id=row["id"]),
                    )
                )
                .mappings()
                .one()
            )
        )
        elapsed = ((row["finished_at"] or datetime.now(UTC)) - row["created_at"]).total_seconds()
        result["elapsed_seconds"] = round(elapsed)
        rate = max(self.settings.vi_openapi_interval_seconds, elapsed / max(1, result["requests"]))
        for group in result["groups"]:
            group["estimate_hours"] = round(group["pending"] * rate / 3600, 2)
        return result

    async def expire(self):
        async with self.engine.begin() as conn:
            if not await conn.scalar(
                text(
                    "SELECT EXISTS(SELECT FROM supplier_offers WHERE vi_until<=now() AND is_available_in_source)"
                )
            ):
                return
            await catalog_lock(conn)
            ids = (
                await conn.scalars(
                    text("""UPDATE supplier_offers SET is_available_in_source=false,
                vi_state=vi_state || jsonb_build_object('status','expired','effective_quantity','0')
                WHERE id IN (SELECT id FROM supplier_offers WHERE vi_until<=now() AND is_available_in_source LIMIT 500)
                RETURNING product_id""")
                )
            ).all()
            if ids:
                await refresh_products(conn, ids)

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
            if "planned" not in stats:
                stats.update(planned=await seed(conn, cycle), done={}, pages=0)
                await self.release(conn, cycle, "running", stats)
                return None
            task = (
                (
                    await conn.execute(
                        text("""SELECT * FROM vi_queries WHERE source_id=:sid AND due<=now()
                AND cycle_id IS DISTINCT FROM :id
                ORDER BY priority,due,key LIMIT 1"""),
                        dict(sid=source["id"], id=cycle["id"]),
                    )
                )
                .mappings()
                .first()
            )
            if not task:
                await self.release(conn, cycle, "succeeded", stats)
                return None
            return dict(cycle), dict(source, _vi_cycle=cycle["id"]), dict(task)

    @staticmethod
    async def release(conn, cycle, status, stats, error=None, delay=0):
        res = await conn.execute(
            text("""UPDATE vi_cycles SET token=NULL,lease_until=NULL,status=:status,
            stats=CAST(:stats AS jsonb),error=:error,next_try=clock_timestamp()+:delay*interval '1 second',
            finished_at=CASE WHEN :status='succeeded' THEN clock_timestamp() END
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
        if not batch:
            return False
        cycle, source, task = batch
        try:
            now = datetime.now(UTC)
            limit = self.settings.vi_products_page_size
            response = await asyncio.to_thread(
                self.client.search, source, task["term"], limit, task["position"]
            )
            await self.finish_page(cycle, source, task, response["products"], limit, now)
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
            retry = isinstance(exc, SourceAccessError) and exc.temporary
            n = task["attempts"] + 1
            delay = max(2 ** min(n, 8), getattr(exc, "retry_after", 0))
            stats = cycle["stats"].copy()
            stats["errors"] = stats.get("errors", 0) + 1
            await conn.execute(
                text("""UPDATE vi_queries SET attempts=:n,outcome='error'
                    WHERE source_id=:sid AND key=:key"""),
                dict(n=n, sid=cycle["source_id"], key=task["key"]),
            )
            await self.release(
                conn, cycle, "running" if retry and n < 3 else "failed", stats, str(exc), delay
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
        found = {term: unique[term]} if exact and term in unique else {} if exact else unique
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
            if not repeated:
                counts = await publish_page(
                    conn, self.publisher, current, cycle["id"], term, found, observed
                )
                for k, v in counts.items():
                    stats[k] = stats.get(k, 0) + v
            if complete:
                if exact and not found:
                    await conn.execute(
                        text("""INSERT INTO vi_results(cycle_id,sku,term,observed_at,outcome)
                       VALUES (:id,:term,:term,:observed,:outcome) ON CONFLICT DO NOTHING"""),
                        dict(id=cycle["id"], term=term, observed=observed, outcome=outcome),
                    )
                group = task["origin"]
                done = stats["done"] = stats["done"].copy()
                done[group] = done.get(group, 0) + 1
                if outcome != "checked":
                    stats[outcome] = stats.get(outcome, 0) + 1
            stats["pages"] += 1
            stats["last"] = {
                "group": task["origin"],
                "position": task["position"],
                "result": outcome,
                "count": len(page),
            }
            stats["remaining"] = max(
                0, sum(stats["planned"].values()) - sum(stats["done"].values())
            )
            stats["eta_hours"] = round(
                stats["remaining"]
                * max(
                    self.settings.vi_openapi_interval_seconds,
                    (observed - cycle["created_at"]).total_seconds() / stats["pages"],
                )
                / 3600,
                1,
            )
            await conn.execute(
                text("""UPDATE vi_queries SET
                position=:offset,pages=:pages,attempts=0,outcome=:outcome,checked_at=clock_timestamp(),
                due=CASE WHEN :complete THEN now()+interval '28 days' ELSE due END,
                cycle_id=:cid WHERE source_id=:sid AND key=:key"""),
                dict(
                    offset=0 if complete else offset,
                    pages=[] if complete else [*task["pages"], digest],
                    outcome=outcome,
                    complete=complete,
                    cid=cycle["id"] if complete else None,
                    sid=sid,
                    key=task["key"],
                ),
            )
            pause = cycle["boundary"] and stats["pages"] >= cycle["boundary"]
            await self.release(conn, cycle, "paused" if pause else "running", stats)
