# app/infrastructure/database/vi_progress.py
"""Фактические затраты на обход конечных категорий и контроль свежести ВИ."""

from datetime import UTC, datetime

from sqlalchemy import text

from app.infrastructure.database.vi_adaptive_report import checkpoint
from app.infrastructure.database.vi_coverage import compare_roots


def phase(stats, name):
    key = stats.get("phase")
    if name != key:
        now = datetime.now(UTC).timestamp()
        if key and "phase_at" in stats:
            times = stats.setdefault("durations", {})
            times[key] = round(times.get(key, 0) + now - stats["phase_at"], 2)
        stats.update(phase=name, phase_at=now)


def progress(stats, task, outcome, interval, observed=None):
    now = datetime.now(UTC).timestamp()
    roots = stats.get("mode") == "roots"
    phase(
        stats,
        "Адаптивный обход"
        if stats.get("mode") == "adaptive"
        else "Главные категории"
        if roots
        else "Конечные категории",
    )
    stats.setdefault("sweep_started", now)
    last = stats.get("last_finished", now)
    if now - last > 10:
        stats["idle_seconds"] = round(stats.get("idle_seconds", 0) + now - last, 2)
    stats.update(last_finished=now, sweep_seconds=round(now - stats["sweep_started"]))
    if observed is not None:
        delta = observed.timestamp() - stats.get("last_started", observed.timestamp())
        if 0 < delta < 10:
            stats["seconds_per_page"] = round(
                stats.get("seconds_per_page", interval) * 0.96 + delta * 0.04, 4
            )
        stats["last_started"] = observed.timestamp()
    b = str(task["bucket"])
    if outcome is not None:
        stats["remaining"] -= 1
        stats["buckets"][b] -= 1
        if outcome in ("checked", "empty"):
            stats["done"]["category"] += 1
            if not task["carried_pages"]:
                sample = stats.setdefault("sample", {}).setdefault(b, [0, 0])
                sample[0] += 1
                sample[1] += task["requests"] + 1
        else:
            stats["incomplete"] += 1
            stats["last_incomplete"] = dict(
                term=task["term"], position=task["position"], reason=outcome
            )
    pages = 0.0
    for bucket, pending in stats["buckets"].items():
        count, total = stats.get("sample", {}).get(bucket, [0, 0])
        if pending and count < (3 if roots else 5):
            return
        if pending:
            pages += pending * total / count
    if outcome is None:
        pages = max(1, pages - task["requests"] - 1)
    if pages and sum(n for n, _ in stats.get("sample", {}).values()) < (3 if roots else 100):
        return
    # Предпочитаем фактическое среднее за проход без длительных пауз.
    active = stats["sweep_seconds"] - stats.get("idle_seconds", 0)
    count = stats["pages"] - stats.get("carried_pages", 0) - stats.get("cached_pages", 0)
    rate = max(
        interval,
        active / max(1, count),
        stats.get("seconds_per_page", interval) if count < 100 else interval,
    )
    stats.update(eta_hours=round(pages * rate / 3600, 2), estimated_pages=round(pages))


async def footprint(conn, cid):
    return dict(
        (
            await conn.execute(
                text("""SELECT count(*) requests,
       count(term) leaf_http,count(*) FILTER(WHERE status IS DISTINCT FROM 200) http_errors,
       round(count(*) FILTER(WHERE started>now()-interval '15 minutes')::numeric/15,2)::float rpm_15,
       round(count(*) FILTER(WHERE started>now()-interval '60 minutes')::numeric/60,2)::float rpm_60,
       coalesce(sum(wait_ms),0) wait_ms,coalesce(sum(network_ms),0) network_ms
       FROM vi_requests WHERE cycle_id=:cid"""),
                dict(cid=cid),
            )
        )
        .mappings()
        .one()
    )


async def mark_unconfirmed(conn, cycle):
    """Флаг для нового расчёта. Остатки, проверка и версии цен остаются прежними."""
    r = await conn.execute(
        text("""WITH previous AS MATERIALIZED (
       SELECT o.id,o.vi_state FROM supplier_offers o LEFT JOIN vi_results v
         ON v.cycle_id=:cid AND v.sku=o.source_item_key
       WHERE o.source_id=:sid AND o.is_available_in_source AND o.vi_state IS NOT NULL
       AND o.vi_state->>'unconfirmed' IS DISTINCT FROM 'true'
       AND (((o.vi_state->>'checked_at')::timestamptz<:start AND
        (o.updated_at<:start OR (v.outcome='unconfirmed' AND o.updated_at<=v.observed_at)))
        OR (v.disputed AND (o.vi_state->>'checked_at')::timestamptz=v.observed_at)) FOR UPDATE OF o),
       changed AS (UPDATE supplier_offers o SET vi_state=o.vi_state||jsonb_build_object('unconfirmed',true),
          updated_at=clock_timestamp() FROM previous p WHERE o.id=p.id RETURNING o.id,o.updated_at)
       INSERT INTO vi_confirmation_changes(cycle_id,offer_id,previous,changed_at)
       SELECT :cid,p.id,p.vi_state,c.updated_at FROM previous p JOIN changed c ON c.id=p.id"""),
        dict(cid=cycle["id"], sid=cycle["source_id"], start=cycle["created_at"]),
    )
    return r.rowcount


async def flag_disputes(conn, cycle):
    """Проверка корней вправе пометить только реально полученные спорные цены."""
    r = await conn.execute(
        text("""WITH previous AS MATERIALIZED (
       SELECT o.id,o.vi_state FROM vi_results v JOIN supplier_offers o ON o.id=v.offer_id
       WHERE v.cycle_id=:cid AND v.disputed AND o.source_id=:sid AND o.is_available_in_source
       AND o.vi_state->>'unconfirmed' IS DISTINCT FROM 'true'
       AND (o.vi_state->>'checked_at')::timestamptz=v.observed_at FOR UPDATE OF o),
       changed AS (UPDATE supplier_offers o SET vi_state=o.vi_state||jsonb_build_object('unconfirmed',true),
          updated_at=clock_timestamp() FROM previous p WHERE o.id=p.id RETURNING o.id,o.updated_at)
       INSERT INTO vi_confirmation_changes(cycle_id,offer_id,previous,changed_at)
       SELECT :cid,p.id,p.vi_state,c.updated_at FROM previous p JOIN changed c ON c.id=p.id"""),
        dict(cid=cycle["id"], sid=cycle["source_id"]),
    )
    return r.rowcount


async def finish_index(conn, cycle, stats, storage=None):
    adaptive = stats.get("mode") == "adaptive"
    roots = stats.get("mode") == "roots"
    if stats.get("phase") != "Индексация":
        phase(stats, "Индексация")
        stats.update(remaining=0, eta_hours=0, index_started=datetime.now(UTC).timestamp())
        stats["needs_confirmation"] = await (
            flag_disputes
            if roots or adaptive or stats.get("incomplete") or stats.get("root_trial")
            else mark_unconfirmed
        )(conn, cycle)
    stats["index_seconds"] = round(datetime.now(UTC).timestamp() - stats["index_started"])
    waiting = await conn.scalar(
        text("""SELECT count(*) FROM product_index_changes x
        WHERE EXISTS(SELECT FROM vi_results r WHERE r.cycle_id=:cid AND r.product_id=x.product_id
        AND r.outcome IN ('created','attached','reactivated','rechecked','unavailable'))"""),
        dict(cid=cycle["id"]),
    )
    stats["index_pending"] = waiting
    if waiting:
        return "running"
    stats.update(await footprint(conn, cycle["id"]))
    outcomes = dict(
        (
            await conn.execute(
                text(
                    "SELECT outcome,count(*) FROM vi_results WHERE cycle_id=:cid GROUP BY outcome"
                ),
                dict(cid=cycle["id"]),
            )
        ).all()
    )
    stats["unique_outcomes"] = outcomes
    incomplete = stats["incomplete"] or stats.get("invalid")
    if adaptive:
        await checkpoint(conn, cycle, stats, storage, finished=True)
        incomplete = not stats["complete"]
    if roots:
        incomplete = not await compare_roots(conn, cycle, stats)
    phase(stats, "Неполное покрытие" if incomplete else "Обновление завершено")
    return "partial" if incomplete else "succeeded"
