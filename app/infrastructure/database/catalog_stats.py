# app/infrastructure/database/catalog_stats.py
"""Снимок шапки и точные размеры живых выборок. Данные калькуляции здесь не хранятся."""

import logging
from time import monotonic
from uuid import UUID

from sqlalchemy import Boolean, Text, Uuid, bindparam, column, table, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

logger = logging.getLogger(__name__)

live = table(
    "catalog_live",
    column("id", Uuid),
    column("name", Text),
    column("maker", Uuid),
    column("sellers", ARRAY(Uuid)),
    column("sources", ARRAY(Uuid)),
    column("shared", Boolean),
)
GLOBAL = UUID(int=0)

# Изменения каталога уже учтены пакетно триггерами. Число строк зависит только
# от числа продавцов, а не от количества товаров или глубины истории.
_READ = text("""
SELECT clock_timestamp() sampled_at, r.revision, g.generation,
       coalesce(a.products,0) products, coalesce(a.offers,0) offers,
       (SELECT coalesce(jsonb_object_agg(key,offers),'{}'::jsonb)
        FROM catalog_sizes WHERE scope='seller' AND offers>0) per_supplier
FROM catalog_generation g CROSS JOIN catalog_cache_revision r
LEFT JOIN catalog_sizes a ON a.scope='all' WHERE g.ready
""")


async def exact(conn):
    row = (await conn.execute(_READ)).mappings().one()
    return dict(row, suppliers=len(row["per_supplier"]))


def sellers(snapshot: dict) -> dict[UUID, int]:
    return {UUID(k): n for k, n in snapshot["per_supplier"].items()}


async def snapshot(conn, interval: int, *, include_sellers: bool = False):
    row = (
        (
            await conn.execute(
                text("""
    SELECT products,offers,suppliers, sampled_at, published_at,checked_at,
           coalesce(checked_at < statement_timestamp()-make_interval(secs=>:age),false) stale,
           CASE WHEN :detail THEN per_supplier END per_supplier
    FROM catalog_stats WHERE singleton
    """),
                dict(age=interval * 2, detail=include_sellers),
            )
        )
        .mappings()
        .one()
    )
    result = dict(row)
    if not include_sellers:
        result.pop("per_supplier")
    return result


async def live_sellers(conn) -> dict[UUID, int]:
    """Числовой контракт API до первой публикации. Одна готовая строка на продавца."""
    rows = await conn.execute(
        text("SELECT key,offers FROM catalog_sizes WHERE scope='seller' AND offers>0")
    )
    return dict(rows.all())


async def remaining(engine, interval: int) -> float:
    async with engine.connect() as conn:
        return (
            float(
                await conn.scalar(
                    text("""
            SELECT extract(epoch FROM started_at + make_interval(secs=>:period)-clock_timestamp())
            FROM catalog_stats WHERE singleton
        """),
                    dict(period=interval),
                )
            )
            + 0.02
        )


async def publish(engine, interval: int) -> str:
    """Блокировка принадлежит транзакции. Изменения после SELECT попадут в следующий такт."""
    start = monotonic()
    revision = None
    async with engine.begin() as conn:
        if not await conn.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtext('procurement/catalog-stats'))")
        ):
            logger.info("Счётчики обновляет другой worker")
            return "busy"
        state = (
            (
                await conn.execute(
                    text("""
        SELECT s.generation, s.published_at, g.generation current_generation,
               statement_timestamp()-s.checked_at age, s.started_at+make_interval(secs=>:period)>statement_timestamp() early
        FROM catalog_stats s CROSS JOIN catalog_generation g WHERE g.ready
        """),
                    dict(period=interval),
                )
            )
            .mappings()
            .one()
        )
        if state["early"]:
            return "early"
        await conn.execute(text("UPDATE catalog_stats SET started_at=clock_timestamp()"))
        try:
            async with conn.begin_nested():
                if state["published_at"] and state["generation"] == state["current_generation"]:
                    await conn.execute(
                        text("""
                        UPDATE catalog_stats SET checked_at=clock_timestamp(), skips=skips+1,
                        last_error=NULL
                    """)
                    )
                    status = "unchanged"
                else:
                    values = await exact(conn)
                    revision = values["revision"]
                    await conn.execute(
                        text("""
                    UPDATE catalog_stats SET sampled_at=:sampled_at, revision=:revision,
                     published_at=clock_timestamp(),checked_at=clock_timestamp(),
                     generation=:generation,products=:products,offers=:offers,suppliers=:suppliers,
                     per_supplier=:per_supplier,runs=runs+1,last_error=NULL
                    """).bindparams(bindparam("per_supplier", type_=JSONB)),
                        values,
                    )
                    status = "published"
        except Exception as exc:
            status = "failed"
            await conn.execute(
                text("""
               UPDATE catalog_stats SET failures=failures+1,last_error=:error
            """),
                dict(error=type(exc).__name__),
            )
            logger.warning("Сохранён прошлый снимок каталога (%s)", type(exc).__name__)
    logger.info(
        "Счётчики каталога %s, ревизия %s, возраст при входе %s, %.3f с",
        status,
        revision,
        state["age"],
        monotonic() - start,
    )
    return status
