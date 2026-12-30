# app/infrastructure/database/enrichment_jobs.py
"""Долговременная очередь карточек и управление фоновым обогащением."""

import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import text

from app.domain.catalog_characteristics import triplet
from app.domain.catalog_characteristics_extractor import source_record
from app.infrastructure.database.active_offers import active_offer_sql
from app.infrastructure.database.characteristics import refresh_products
from app.infrastructure.database.enrichment_inputs import (
    ELIGIBLE,
    OFFER_TABLES,
    PENDING,
    VLM_ALLOWED,
    input_columns,
    inputs,
    next_products,
)
from app.infrastructure.database.jobs import Conflict, log
from app.infrastructure.database.product_identity import catalog_lock

KIND = "catalog_enrich"
ACTIVE = "('queued','running','paused')"
GUARD = "SELECT pg_advisory_xact_lock(hashtextextended('catalog enrichment registration',0))"


async def register(conn, mode, options=None):
    await conn.execute(text(GUARD))
    current = (
        (
            await conn.execute(
                text(f"""SELECT id,parameters FROM processing_jobs WHERE kind=:kind
        AND parameters->>'mode'=:mode AND status IN {ACTIVE} FOR UPDATE"""),
                dict(kind=KIND, mode=mode),
            )
        )
        .mappings()
        .first()
    )
    params = {"mode": mode, **(options or {})}
    if current:
        if current["parameters"] != params:
            raise Conflict("Уже зарегистрировано задание с другими параметрами")
        return current["id"]
    jid = uuid4()
    await conn.execute(
        text("""INSERT INTO processing_jobs(id,kind,actor,status,parameters,progress)
        VALUES(:id,:kind,:actor,'queued',CAST(:params AS jsonb),'{"selected": 0,"processed": 0}'::jsonb)"""),
        dict(
            id=jid,
            kind=KIND,
            actor="import" if mode == "auto" else "cli",
            params=json.dumps(params),
        ),
    )
    return jid


async def add_items(conn, jid, ids):
    if not ids:
        return 0
    result = await conn.execute(
        text("""INSERT INTO catalog_enrichment_items(job_id,product_id)
        SELECT :job,id FROM unnest(CAST(:ids AS uuid[])) AS id
        ON CONFLICT DO NOTHING RETURNING product_id"""),
        dict(job=jid, ids=ids),
    )
    return len(result.all())


async def enqueue_selective(conn, price_id, previous_id=None):
    """Включает также новые предложения на старых карточках, не ставит в очередь смену цены."""
    ids = await conn.scalars(
        text(f"""
        SELECT DISTINCT o.product_id FROM {OFFER_TABLES}
        JOIN products p ON p.id=o.product_id
        JOIN price_list_items i ON i.offer_id=o.id AND i.source_id=o.source_id
        LEFT JOIN price_list_items prior ON prior.price_list_id=:previous AND prior.offer_id=i.offer_id AND prior.is_primary
        WHERE i.price_list_id=:price AND i.is_primary AND {active_offer_sql()}
          AND (prior.id IS NULL OR o.characteristic_extraction IS NOT NULL OR
              (src.adapter='ldrf' AND prior.original_payload->>'_available'='false') OR
              (SELECT jsonb_object_agg(k,v) FROM jsonb_each(i.original_payload) f(k,v) WHERE k=ANY(CAST(:fields AS text[])))
              IS DISTINCT FROM
              (SELECT jsonb_object_agg(k,v) FROM jsonb_each(prior.original_payload) f(k,v) WHERE k=ANY(CAST(:fields AS text[]))))
          AND {PENDING}
    """),
        dict(
            price=price_id,
            previous=previous_id,
            fields=input_columns() + ["_identity", "name", "_groups"],
        ),
    )
    await schedule(conn, list(ids), True)


async def enqueue_cards(conn, ids, *, technical_change=False):
    if not ids:
        return
    eligible = list(
        await conn.scalars(
            text(f"""SELECT p.id FROM products p WHERE p.id=ANY(CAST(:ids AS uuid[]))
        AND {ELIGIBLE}"""),
            dict(ids=list(ids), supplier=None),
        )
    )
    await schedule(conn, eligible, technical_change)


async def schedule(conn, eligible, technical_change):
    if eligible:
        jid = await register(conn, "auto")
        n = await add_items(conn, jid, eligible)
        if technical_change:
            # Новая редакция уже завершённой позиции — отдельная единица работы в том же задании.
            reopened = await conn.execute(
                text("""UPDATE catalog_enrichment_items i
                    SET status='pending', attempts=0, partial=NULL, reason=NULL
                    WHERE i.job_id=:job AND i.product_id=ANY(CAST(:ids AS uuid[]))
                    AND i.status<>'pending' AND NOT EXISTS (
                        SELECT 1 FROM catalog_enrichment_items other
                        WHERE other.product_id=i.product_id AND other.status='pending')
                    RETURNING i.product_id"""),
                dict(job=jid, ids=eligible),
            )
            n += len(reopened.all())
        await conn.execute(
            text("""UPDATE processing_jobs SET progress=jsonb_set(progress,'{selected}',
            to_jsonb(coalesce((progress->>'selected')::int,0)+:n)) WHERE id=:job"""),
            dict(job=jid, n=n),
        )


async def invalidate_changed(conn, source_id=None, *, products=None):
    """Проверяет только ранее извлечённые источники. Коммерческие поля в хеш не входят."""
    after = None
    while True:
        rows = (
            await conn.execute(
                text(f"""SELECT o.id,o.product_id FROM {OFFER_TABLES}
            JOIN products p ON p.id=o.product_id
            WHERE (CAST(:source AS uuid) IS NULL OR o.source_id=:source) AND {active_offer_sql()}
            AND {VLM_ALLOWED}
            AND (CAST(:products AS uuid[]) IS NULL OR o.product_id=ANY(CAST(:products AS uuid[])))
            AND o.characteristic_extraction IS NOT NULL AND NOT (o.characteristic_extraction ? 'stale')
            AND (CAST(:after AS uuid) IS NULL OR o.id>:after)
            ORDER BY o.id LIMIT 500"""),
                dict(source=source_id, after=after, products=products),
            )
        ).all()
        if not rows:
            break
        after = rows[-1].id
        selected = await inputs(conn, [r.product_id for r in rows], offer_ids=[r.id for r in rows])
        stale = [
            v
            for v in selected.values()
            if v["previous"].get("hash") != v["hash"]
            and any(
                v["previous"].get("input", {}).get(k) != field
                for k, field in v["fields"].items()
                if k != "catalog_name"
            )
        ]
        if stale:
            await conn.execute(
                text("""UPDATE supplier_offers SET characteristic_extraction=characteristic_extraction
                 || '{"stale": true}'::jsonb WHERE id=ANY(CAST(:ids AS uuid[]))"""),
                dict(ids=[r["offer_id"] for r in stale]),
            )
            ids = {r["product_id"] for r in stale}
            await refresh_products(conn, ids)
            await schedule(conn, list(ids), True)


async def enqueue_observations(conn, products):
    """API-наблюдения без отдельного файла обрабатываются наравне с прайсами."""
    if not products:
        return
    await invalidate_changed(conn, products=list(products))
    pending = await inputs(conn, list(products), selective_only=True)
    await schedule(conn, list(pending), True)


async def _batch_log(conn, job, metrics, result="succeeded"):
    """Один журнал отправки для очереди, ручной проверки, повторов и ошибок."""
    await log(
        conn,
        "catalog_enrich_batch",
        job["actor"],
        result,
        job_id=job["id"],
        details={**metrics, "retry": job["retry"]},
    )


class EnrichmentJobs:
    def __init__(self, engine, settings):
        self.engine, self.s = engine, settings

    async def start(self, limit=None, supplier=None, sample=False):
        if limit is not None and limit <= 0 or sample and (not limit or limit > 10000):
            raise ValueError("Для выборки задайте положительный лимит до 10000 товаров")
        async with self.engine.begin() as conn:
            jid = await register(
                conn,
                "initial",
                dict(limit=limit, supplier=str(supplier) if supplier else None, sample=sample),
            )
            return dict(
                (
                    await conn.execute(
                        text("""SELECT id AS job_id,status,parameters,progress
                FROM processing_jobs WHERE id=:id"""),
                        dict(id=jid),
                    )
                )
                .mappings()
                .one()
            )

    async def control(self, action, jid=None, *, auto=False, retry_failed=False):
        async with self.engine.begin() as conn:
            await conn.execute(text(GUARD))
            row = (
                (
                    await conn.execute(
                        text("""SELECT * FROM processing_jobs WHERE kind=:kind AND
               ((CAST(:job AS uuid) IS NOT NULL AND id=:job) OR (CAST(:job AS uuid) IS NULL AND parameters->>'mode'=:mode))
               ORDER BY created_at DESC LIMIT 1 FOR UPDATE"""),
                        dict(kind=KIND, job=jid, mode="auto" if auto else "initial"),
                    )
                )
                .mappings()
                .first()
            )
            if not row:
                if action != "status":
                    raise ValueError("Задание обогащения не найдено")
                return {"status": "not_started"}
            job = dict(row)
            progress = dict(job["progress"])
            state = job["status"]
            if action == "pause" and state in ("queued", "running"):
                progress["pause_requested"] = True
                if state == "queued":
                    state = "paused"
            if action == "resume":
                if retry_failed:
                    if state == "running":
                        raise Conflict("Дождитесь завершения пакета перед повтором ошибок")
                    if await conn.scalar(
                        text(f"""SELECT EXISTS(SELECT 1 FROM processing_jobs WHERE kind=:kind
                        AND parameters->>'mode'=:mode AND id<>:job AND status IN {ACTIVE})"""),
                        dict(kind=KIND, mode=job["parameters"]["mode"], job=job["id"]),
                    ):
                        raise Conflict("Уже активно другое задание в этом режиме")
                    reset = await conn.execute(
                        text("""UPDATE catalog_enrichment_items i SET status='pending',attempts=0,reason=NULL
                        WHERE job_id=:job AND status='failed' AND NOT EXISTS (SELECT 1 FROM catalog_enrichment_items j
                        WHERE j.product_id=i.product_id AND j.status='pending') RETURNING product_id"""),
                        dict(job=job["id"]),
                    )
                    n = len(reset.all())
                    progress["failed"] = max(0, progress.get("failed", 0) - n)
                    progress["processed"] = max(0, progress.get("processed", 0) - n)
                    if n:
                        state = "queued"
                if state == "paused":
                    state = "queued"
                progress.pop("pause_requested", None)
                progress.pop("retry_at", None)
                progress.pop("service_failures", None)
            if action != "status":
                await conn.execute(
                    text("""UPDATE processing_jobs SET status=CAST(:state AS varchar),progress=CAST(:progress AS jsonb),
                     error=NULL,finished_at=CASE WHEN CAST(:state AS varchar)='queued' THEN NULL ELSE finished_at END,updated_at=now() WHERE id=:id"""),
                    dict(id=job["id"], state=state, progress=json.dumps(progress)),
                )
            return dict(
                job_id=job["id"],
                status=state,
                parameters=job["parameters"],
                progress=progress,
                error=job["error"] if action == "status" else None,
                lease_until=job["lease_until"],
            )

    async def review(self, offer_ids):
        """Собирает ответы в журнале задания. Рабочие извлечения не изменяются."""
        ids = sorted({str(UUID(str(ident))) for ident in offer_ids})
        if not ids:
            raise ValueError("Нет предложений для повторной проверки")
        async with self.engine.begin() as conn:
            jid = await register(conn, "review", dict(offers=ids))
            await conn.execute(
                text(
                    """UPDATE processing_jobs SET progress=jsonb_set(progress,'{selected}',to_jsonb(CAST(:n AS int))) WHERE id=:job"""
                ),
                dict(job=jid, n=len(ids)),
            )
            return dict(job_id=jid, selected=len(ids))

    async def _review_batch(self, conn, params, state, size):
        retry = state.get("retry_ids", {})
        start = state.get("cursor", 0)
        batch = list(retry) if retry else params["offers"][start : start + size]
        ids = [UUID(oid) for oid in batch]
        pids = list(
            await conn.scalars(
                text("SELECT product_id FROM supplier_offers WHERE id=ANY(CAST(:ids AS uuid[]))"),
                dict(ids=ids),
            )
        )
        records = await inputs(conn, pids, offer_ids=ids)
        return {oid: records.get(oid) for oid in ids}

    async def _review_save(self, conn, job, items, ready, metrics):
        p = await self.locked(conn, job)
        tries = p.get("retry_ids", {})
        if not tries:
            p["cursor"] = p.get("cursor", 0) + len(items)
        again = {}
        for oid, (status, value) in ready.items():
            src = items[oid]
            if status == "retry":
                attempt = tries.get(str(oid), 0) + 1
                if attempt < 3:
                    again[str(oid)] = attempt
                    continue
                status = "failed"
            if src and isinstance(value, dict) and value.get("cache"):
                # Статус pending зарезервирован для публикаций. Сохраняем несколько SKU карточки.
                await conn.execute(
                    text("""INSERT INTO catalog_enrichment_items(job_id,product_id,status,partial)
                    VALUES(:job,:pid,:status,CAST(:values AS jsonb))
                    ON CONFLICT (job_id,product_id) DO UPDATE SET partial=catalog_enrichment_items.partial||excluded.partial"""),
                    dict(
                        job=job["id"],
                        pid=src["product_id"],
                        status=status,
                        values=json.dumps({str(oid): value["cache"]}, ensure_ascii=False),
                    ),
                )
            p["processed"] += 1
            p[status] = p.get(status, 0) + 1
        p["retry_ids"] = again
        for key in (
            "requests",
            "seconds",
            "prompt_tokens",
            "completion_tokens",
            "incomplete",
            "sent",
        ):
            p[key] = round(p.get(key, 0) + metrics[key], 3)
        p["last_batch"] = metrics
        p.pop("retry_at", None)
        p.pop("service_failures", None)
        await _batch_log(conn, job, metrics)
        await self._release(conn, job["id"], p, "paused" if p.get("pause_requested") else "queued")

    async def review_answers(self, jid):
        async with self.engine.connect() as conn:
            entries = await conn.scalars(
                text("""SELECT i.partial FROM catalog_enrichment_items i JOIN processing_jobs j ON j.id=i.job_id
                WHERE j.id=:id AND j.kind=:kind AND j.parameters->>'mode'='review'"""),
                dict(id=jid, kind=KIND),
            )
            return {
                k: dict(hash=v["key"], proposals=v["proposals"], model=v["model"])
                for entry in entries
                for k, v in entry.items()
            }

    async def claim(self):
        async with self.engine.begin() as conn:
            if not await conn.scalar(
                text(
                    "SELECT pg_try_advisory_xact_lock(hashtextextended('catalog enrichment registration',0))"
                )
            ):
                return None
            await conn.execute(
                text("""UPDATE processing_jobs SET status=CASE WHEN progress->>'pause_requested'='true'
                THEN 'paused' ELSE 'queued' END,lease_token=NULL,lease_until=NULL WHERE kind=:kind AND status='running'
                AND lease_until<now()"""),
                dict(kind=KIND),
            )
            busy = await conn.scalar(
                text("""SELECT EXISTS(SELECT 1 FROM processing_jobs WHERE
                (kind=:kind AND status='running') OR (kind='spec_pricing' AND status IN ('queued','running')))"""),
                dict(kind=KIND),
            )
            if busy:
                return None
            row = (
                (
                    await conn.execute(
                        text("""SELECT * FROM processing_jobs WHERE kind=:kind AND status='queued'
                AND coalesce((progress->>'retry_at')::timestamptz,'-infinity')<=now()
                ORDER BY updated_at,created_at LIMIT 1 FOR UPDATE SKIP LOCKED"""),
                        dict(kind=KIND),
                    )
                )
                .mappings()
                .first()
            )
            if not row:
                return None
            job = dict(row)
            params = job["parameters"]
            state = dict(job["progress"])
            size = self.s.catalog_vlm_batch

            async def pending():
                return (
                    await conn.execute(
                        text("""SELECT product_id,attempts FROM catalog_enrichment_items
                    WHERE job_id=:job AND status='pending' ORDER BY attempts DESC,product_id LIMIT :size"""),
                        dict(job=job["id"], size=size),
                    )
                ).all()

            review = params["mode"] == "review"
            if review:
                data = await self._review_batch(conn, params, state, size)
                batch = list(data)
            else:
                batch = await pending()
            if not batch and params["mode"] == "initial" and not state.get("scan_done"):
                remaining = params["limit"] - state["selected"] if params.get("limit") else size
                count = remaining if params.get("sample") else min(size, remaining)
                ids = await next_products(
                    conn, state.get("after"), count, params.get("supplier"), params.get("sample")
                )
                state["selected"] += await add_items(conn, job["id"], ids)
                if ids:
                    state["after"] = str(ids[-1])
                state["scan_done"] = (
                    len(ids) < count
                    or bool(params.get("sample"))
                    or (params.get("limit") is not None and state["selected"] >= params["limit"])
                )
                batch = await pending()
            if not batch:
                complete = params["mode"] in ("auto", "review") or state.get("scan_done")
                await self._release(conn, job["id"], state, "succeeded" if complete else "queued")
                return None
            if not review and batch[0].attempts:
                batch = [r for r in batch if r.attempts][: max(1, size // 2)]
            ids = [] if review else [r.product_id for r in batch]
            job["lease_token"] = uuid4()
            job["progress"] = state
            await conn.execute(
                text("""UPDATE processing_jobs SET status='running',lease_token=:token,lease_until=:until,
                started_at=coalesce(started_at,now()),progress=CAST(:state AS jsonb),updated_at=now() WHERE id=:job"""),
                dict(
                    job=job["id"],
                    token=job["lease_token"],
                    until=datetime.now(UTC) + timedelta(seconds=self.s.catalog_vlm_timeout + 90),
                    state=json.dumps(state),
                ),
            )
            if review:
                job["retry"] = bool(state.get("retry_ids"))
                return job, data
            data = await inputs(conn, ids, params.get("supplier"))
            job["retry"] = bool(batch[0].attempts)

            return job, {i: data.get(i) for i in ids}

    async def _release(self, conn, jid, progress, status, error=None):
        await conn.execute(
            text("""UPDATE processing_jobs SET status=CAST(:status AS varchar),progress=CAST(:progress AS jsonb),error=:error,
            lease_token=NULL,lease_until=NULL,updated_at=clock_timestamp(),
            finished_at=CASE WHEN CAST(:status AS varchar)='succeeded' THEN clock_timestamp() ELSE NULL END WHERE id=:job"""),
            dict(
                job=jid,
                status=status,
                progress=json.dumps(progress, ensure_ascii=False),
                error=error,
            ),
        )

    async def locked(self, conn, job):
        row = (
            await conn.execute(
                text("""SELECT progress FROM processing_jobs WHERE id=:id AND status='running'
            AND lease_token=:token FOR UPDATE"""),
                dict(id=job["id"], token=job["lease_token"]),
            )
        ).first()
        if not row:
            raise Conflict("Аренда пакета утрачена")
        return dict(row.progress)

    async def interrupted(self, job, metrics):
        async with self.engine.begin() as conn:
            p = await self.locked(conn, job)
            await _batch_log(conn, job, metrics, "interrupted")
            await self._release(
                conn, job["id"], p, "paused" if p.get("pause_requested") else "queued"
            )

    async def unavailable(self, job, error, seconds, metrics):
        async with self.engine.begin() as conn:
            p = await self.locked(conn, job)
            await _batch_log(conn, job, metrics, "failed")
            failures = p.get("service_failures", 0) + 1
            p.update(
                service_failures=failures,
                retry_at=(datetime.now(UTC) + timedelta(seconds=30 * failures)).isoformat(),
            )
            p["requests"] = p.get("requests", 0) + 1
            p["service_retries"] = p.get("service_retries", 0) + int(failures > 1)
            p["seconds"] = round(p.get("seconds", 0) + seconds, 3)
            await self._release(
                conn,
                job["id"],
                p,
                "paused" if failures >= 3 or p.get("pause_requested") else "queued",
                error,
            )

    async def save(self, job, items, ready, metrics):
        async with self.engine.begin() as conn:
            if job["parameters"]["mode"] == "review":
                await self._review_save(conn, job, items, ready, metrics)
                return
            await catalog_lock(conn)
            p = await self.locked(conn, job)
            expected = [i["offer_id"] for i in items.values() if i]
            if expected:
                by_offer = await inputs(
                    conn, list(items), job["parameters"].get("supplier"), offer_ids=expected
                )
                current = {pid: by_offer.get(i["offer_id"]) for pid, i in items.items() if i}
            else:
                current = await inputs(conn, list(items), job["parameters"].get("supplier"))
            updated = []
            for pid, (state, payload) in ready.items():
                src = items[pid]
                actual = current.get(pid)
                if not actual:
                    state, payload = "skipped", None
                elif expected and any(
                    src[k] != actual[k]
                    for k in (
                        "previous",
                        "version_id",
                        "observation_id",
                        "api_id",
                        "product_id",
                        "source_id",
                    )
                ):
                    state, payload = "retry", "Изменилась редакция предложения"
                elif not src or (src["hash"], src["offer_id"]) != (
                    actual["hash"],
                    actual["offer_id"],
                ):
                    state, payload = "retry", "Технический источник изменился во время запроса"
                item = (
                    (
                        await conn.execute(
                            text("""SELECT attempts,partial FROM catalog_enrichment_items
                    WHERE job_id=:job AND product_id=:pid FOR UPDATE"""),
                            dict(job=job["id"], pid=pid),
                        )
                    )
                    .mappings()
                    .one()
                )
                partial = item["partial"] or {}
                facts = {
                    (triplet(f), f.get("original_name"), f.get("role")): f
                    for f in partial.get("facts", [])
                    if actual
                    and partial.get("hash") == actual["hash"]
                    and partial.get("offer_id") == str(actual["offer_id"])
                }
                reason = None
                if isinstance(payload, dict):
                    facts.update(
                        {
                            (triplet(f), f.get("original_name"), f.get("role")): f
                            for f in payload["facts"]
                        }
                    )
                if state == "retry":
                    reason = payload if isinstance(payload, str) else "Неполная структура полей"
                    if item["attempts"] + 1 >= 3:
                        state = "failed"
                if state in ("enriched", "empty"):
                    state = "enriched" if facts else "empty"
                if state in ("enriched", "empty"):
                    source = source_record(
                        src,
                        dict(payload, facts=list(facts.values())),
                        self.s.spec_vlm_model,
                        datetime.now(UTC).isoformat(),
                    )
                    await conn.execute(
                        text(
                            "UPDATE supplier_offers SET characteristic_extraction=CAST(:value AS jsonb) WHERE id=:offer"
                        ),
                        dict(offer=src["offer_id"], value=json.dumps(source, ensure_ascii=False)),
                    )
                    updated.append(pid)
                    p["facts"] = p.get("facts", 0) + len(facts)
                await conn.execute(
                    text("""UPDATE catalog_enrichment_items SET status=:status,reason=:reason,attempts=attempts+1,
                    partial=CAST(:partial AS jsonb) WHERE job_id=:job AND product_id=:pid"""),
                    dict(
                        job=job["id"],
                        pid=pid,
                        status="pending" if state == "retry" else state,
                        reason=reason,
                        partial=json.dumps(
                            {
                                "hash": src["hash"],
                                "offer_id": str(src["offer_id"]),
                                "facts": list(facts.values()),
                            }
                            if state in ("retry", "failed") and facts and src
                            else {}
                        ),
                    ),
                )
                if state != "retry":
                    p["processed"] = p.get("processed", 0) + 1
                    p[state] = p.get(state, 0) + 1
            if updated:
                await refresh_products(conn, updated)
                # У одной карточки могут появиться два новых предложения за один пакет.
                more = await inputs(
                    conn, updated, job["parameters"].get("supplier"), selective_only=True
                )
                if more:
                    await conn.execute(
                        text("""UPDATE catalog_enrichment_items
                        SET status='pending', attempts=0, partial=NULL, reason=NULL
                        WHERE job_id=:job AND product_id=ANY(CAST(:ids AS uuid[]))"""),
                        dict(ids=list(more), job=job["id"]),
                    )
                    p["selected"] += len(more)
            for key in ("requests", "prompt_tokens", "completion_tokens", "seconds", "incomplete"):
                p[key] = round(p.get(key, 0) + metrics[key], 3)
            p["retries"] = p.get("retries", 0) + int(job["retry"] and metrics["requests"] > 0)
            p["last_batch"] = metrics
            p.pop("service_failures", None)
            p.pop("retry_at", None)
            await _batch_log(conn, job, metrics)
            await self._release(
                conn, job["id"], p, "paused" if p.get("pause_requested") else "queued"
            )
