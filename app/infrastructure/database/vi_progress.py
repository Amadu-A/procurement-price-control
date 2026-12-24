# app/infrastructure/database/vi_progress.py
"""Агрегаты единого цикла ВИ. Прогноз отражает неизвестную глубину выдачи."""

from datetime import UTC, datetime

from sqlalchemy import text

PHASES = {
    "category": "Категории",
    "discovery": "Поиск по дополнительным запросам",
    "lost": "Исчезновения из XML",
    "control": "Контрольные коды",
    "extra": "Подтверждение предложений",
    "article": "Артикулы производителей",
}


def phase(stats, name):
    key = stats.get("phase")
    if name != key:
        now = datetime.now(UTC).timestamp()
        if key and "phase_at" in stats:
            times = stats.setdefault("durations", {})
            times[key] = round(times.get(key, 0) + now - stats["phase_at"], 2)
        stats.update(phase=name, phase_at=now)


def progress(stats, origin, complete, interval, observed=None):
    if complete:
        stats["done"][origin] = stats["done"].get(origin, 0) + 1
    phase(stats, PHASES[origin])
    remaining = sum(stats["planned"].values()) - sum(stats["done"].values())
    if observed is not None:
        rate = stats.get("seconds_per_page", interval)
        delta = observed.timestamp() - stats.get("last_started", observed.timestamp())
        if 0 < delta <= 60:
            rate = rate * 0.96 + delta * 0.04
        stats.update(seconds_per_page=round(rate, 4), last_started=observed.timestamp())
    rate = max(stats.get("seconds_per_page", interval), interval)
    sections = stats["planned"].get("category", 0) - stats["done"].get("category", 0)
    # Среднюю глубину оцениваем по уже завершённым разделам. Сначала
    # дают ориентир объём XML и число запросов, затем фактические страницы.
    finished = stats["done"].get("category", 0)
    baseline = (
        stats.get("xml_rows", 0)
        / stats.get("page_size", 40)
        / max(1, stats["planned"].get("category", 0))
    )
    # До репрезентативной выборки снижаем вес единичных крупных рубрик.
    depth = (stats.get("section_pages", 0) + 100 * baseline) / (finished + 100)
    depth = max(1, depth)
    stats.update(
        remaining=remaining,
        sections_left=sections,
        eta_min=round(max(remaining, remaining + sections * (depth * 0.5 - 1)) * rate / 3600, 2),
        eta_hours=round((remaining + sections * (depth * 2 - 1)) * rate / 3600, 2),
        depth=round(depth, 2),
    )


async def footprint(conn, cid):
    return dict(
        (
            await conn.execute(
                text("""SELECT count(*) requests,
       coalesce(max(n),0) peak_rpm,count(*) FILTER(WHERE status IS DISTINCT FROM 200) http_errors
       FROM (SELECT status,count(*) OVER(ORDER BY started RANGE BETWEEN interval '60 seconds'
         PRECEDING AND CURRENT ROW) n FROM vi_requests WHERE cycle_id=:cid) a"""),
                dict(cid=cid),
            )
        )
        .mappings()
        .one()
    )


async def finish_index(conn, cycle, stats):
    phase(stats, "Индексация")
    stats.update(remaining=0, eta_hours=0, eta_min=0)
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
    incomplete = any(stats.get(k) for k in ("truncated", "repeated", "invalid", "rejected"))
    phase(stats, "Неполное покрытие" if incomplete else "Обновление завершено")
    return "partial" if incomplete else "succeeded"


async def mark_unconfirmed(conn, cycle, task, observed):
    """Фиксируем неопределённость только конкретного проверяемого SKU."""
    if task["origin"] not in ("control", "lost", "extra"):
        return 0
    return int(
        bool(
            await conn.scalar(
                text("""
       UPDATE supplier_offers o SET vi_state=(vi_state-'check_required') ||
          jsonb_build_object('unconfirmed',true,'attempt_at',CAST(:observed AS timestamptz),
          'status',CASE WHEN is_available_in_source THEN vi_state->>'status' ELSE 'unconfirmed' END),
          updated_at=:observed
       WHERE o.source_id=:sid AND o.source_item_key=:term AND o.vi_state IS NOT NULL
       AND o.updated_at<=:observed AND NOT EXISTS(SELECT FROM vi_results r WHERE
         r.cycle_id=:cid AND r.sku=o.source_item_key AND r.outcome IN
         ('created','attached','reactivated','rechecked','xml','unavailable','newer'))
       RETURNING is_available_in_source"""),
                dict(sid=cycle["source_id"], term=task["term"], observed=observed, cid=cycle["id"]),
            )
        )
    )
