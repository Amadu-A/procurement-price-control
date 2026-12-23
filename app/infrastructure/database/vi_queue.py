# app/infrastructure/database/vi_queue.py
"""Конечный план дополнения. Очередь принадлежит серии и переживает смену XML."""

import json
from uuid import uuid4

from sqlalchemy import select, text

from app.application.vi_openapi import ADAPTER, BASE, MOSCOW
from app.infrastructure.database.jobs import Conflict, log
from app.infrastructure.database.schema import price_lists, sources

OPEN = "('queued','running','paused','failed')"
STAGE = "XML обновлён, дополнение не завершено"


def validate(source):
    if (
        source["adapter"] != ADAPTER
        or source["kind"] != "openapi"
        or not source["enabled"]
        or source["url"] != BASE
        or source["config"].get("region_id", MOSCOW) != MOSCOW
    ):
        raise Conflict("Требуется действующий московский источник OpenAPI")


async def register(conn, source, parent=None, *, boundary=None):
    """Только регистрация. План строится в worker после фиксации XML."""
    validate(source)
    sid = source["id"]
    snapshot = await conn.scalar(
        select(price_lists.c.id).where(price_lists.c.source_id == sid, price_lists.c.is_current)
    )
    if not snapshot:
        raise Conflict("Нет принятого XML")
    active = (
        (
            await conn.execute(
                text(f"""SELECT id,source_id,snapshot,parent,status,stats FROM vi_cycles
        WHERE source_id=:sid AND status IN {OPEN} FOR UPDATE"""),
                dict(sid=sid),
            )
        )
        .mappings()
        .first()
    )
    if active:
        if active["snapshot"] == snapshot and (not parent or active["parent"] == parent):
            return active["id"]
        await announce(conn, active, "superseded", active["stats"])
        await conn.execute(
            text("""UPDATE vi_cycles SET status='superseded',finished_at=clock_timestamp(),token=NULL
             WHERE id=:id"""),
            dict(id=active["id"]),
        )
    cid = uuid4()
    await conn.execute(
        text("""INSERT INTO vi_cycles(id,source_id,snapshot,parent,revision,manual,status,boundary)
         VALUES(:id,:sid,:snapshot,:parent,:rev,:manual,'queued',:boundary)"""),
        dict(
            id=cid,
            sid=sid,
            snapshot=snapshot,
            parent=parent,
            rev=source["revision"],
            manual=parent is None,
            boundary=boundary,
        ),
    )
    await log(
        conn,
        "vi_products",
        "operator" if not parent else "import",
        "queued",
        source_id=sid,
        job_id=parent,
        details={"cycle": str(cid), "stage": "XML принят, дополнение в очереди"},
    )
    return cid


async def seed(conn, cycle):
    sid = cycle["source_id"]
    ctx = dict(sid=sid, snap=cycle["snapshot"])
    # Начальный запуск после миграции. Не пересчитываем разницу по двум последним
    # файлам после каждого 304 и не записываем фиктивный складской остаток.
    if not await conn.scalar(
        text("""SELECT EXISTS(SELECT FROM vi_cycles
        WHERE source_id=:sid AND stats ? 'planned')"""),
        ctx,
    ):
        await conn.execute(
            text("""WITH prior AS (
          SELECT id FROM price_lists WHERE source_id=:sid AND NOT is_current
          AND accepted_at IS NOT NULL ORDER BY accepted_at DESC LIMIT 1)
          UPDATE supplier_offers o SET vi_state=jsonb_build_object('source','xml','status','pending','effective_quantity','0')
          FROM prior p,price_list_items i WHERE i.price_list_id=p.id AND i.offer_id=o.id AND i.is_primary
          AND o.source_id=:sid AND NOT o.is_available_in_source AND o.vi_state IS NULL"""),
            ctx,
        )
    # Снова попавшие в XML ключи обслуживаются штатным импортом.
    await conn.execute(
        text("""DELETE FROM vi_queries q USING supplier_offers o WHERE q.source_id=:sid
        AND o.source_id=q.source_id AND o.source_item_key=q.term AND o.vi_state IS NULL
        AND o.is_available_in_source AND q.origin IN ('lost','extra','control','history')"""),
        ctx,
    )
    await conn.execute(
        text("""INSERT INTO vi_queries AS q(source_id,key,term,origin,priority,due)
        SELECT :sid,lower(o.source_item_key),o.source_item_key,
          CASE WHEN o.is_available_in_source THEN 'extra'
               WHEN o.vi_state->>'status'='pending' THEN 'lost' ELSE 'history' END,
          CASE WHEN o.is_available_in_source THEN 0
               WHEN o.vi_state->>'status'='pending' THEN 1 ELSE 6 END, now()
        FROM supplier_offers o WHERE o.source_id=:sid AND (o.vi_state IS NOT NULL OR NOT o.is_available_in_source)
          AND o.source_item_key ~ '^[0-9]{1,18}$'
        ON CONFLICT(source_id,key) DO UPDATE SET
          priority=CASE WHEN q.origin='control' THEN -1 ELSE excluded.priority END,
          origin=CASE WHEN q.origin='control' THEN q.origin ELSE excluded.origin END,
          due=CASE WHEN excluded.priority=0 OR (excluded.priority=1 AND q.origin NOT IN ('lost','control'))
               THEN now() ELSE q.due END"""),
        ctx,
    )
    # Ищем полное обозначение, не собственный код заказа стороннего поставщика.
    await conn.execute(
        text("""WITH codes AS (
        SELECT btrim(a.code) code,CASE WHEN src.adapter='santech' AND lower(o.original_brand) IN ('era','эра') THEN 2
             WHEN src.adapter='santech' THEN 3 ELSE 5 END AS priority
        FROM supplier_offers o JOIN supplier_sources src ON src.id=o.source_id
        JOIN suppliers s ON s.id=o.supplier_id JOIN products p ON p.id=o.product_id
        CROSS JOIN LATERAL (VALUES(o.mpn_raw),(o.supplier_article)) a(code)
        WHERE s.archived_at IS NULL AND p.archived_at IS NULL AND o.supplier_id<>:seller
        AND o.current_version_id IS NOT NULL AND o.is_available_in_source
        AND a.code IS DISTINCT FROM o.ens_number AND a.code IS DISTINCT FROM o.jde_number
        AND a.code IS NOT NULL AND length(a.code) BETWEEN 4 AND 90
        AND (o.original_brand IS NOT NULL OR o.original_manufacturer IS NOT NULL)
        AND a.code ~ '[0-9]' AND a.code ~ '[a-zA-Zа-яА-Я]'
        AND a.code !~ '[[:cntrl:]]|://|@'
        AND NOT EXISTS(SELECT FROM supplier_offers v WHERE v.source_id=:sid
             AND v.product_id=o.product_id AND v.is_available_in_source))
        INSERT INTO vi_queries(source_id,key,term,origin,priority)
        SELECT :sid,lower(code),min(code),'article',min(priority) FROM codes GROUP BY lower(code)
        ON CONFLICT DO NOTHING"""),
        dict(
            sid=sid,
            seller=await conn.scalar(select(sources.c.supplier_id).where(sources.c.id == sid)),
        ),
    )
    # Первичные зоны расширения. Дальше их можно дополнить через --search.
    if not await conn.scalar(
        text("SELECT 1 FROM vi_queries WHERE origin='discovery' AND source_id=:sid LIMIT 1"), ctx
    ):
        await signal(conn, sid, ("ERA", "Анемостаты", "VALTEC", "Шуруповерты"), "discovery")
    return dict(
        (
            await conn.execute(
                text("""SELECT origin,count(*) FROM vi_queries
      WHERE source_id=:sid AND due<=now() GROUP BY origin"""),
                ctx,
            )
        ).all()
    )


async def signal(conn, sid, terms, origin):
    import re

    for term in dict.fromkeys(terms):
        if (
            not term.strip()
            or len(term) > 120
            or (origin == "control" and not re.fullmatch("[0-9]{1,18}", term))
        ):
            raise Conflict("Недопустимый поисковый запрос ВИ")
        await conn.execute(
            text("""INSERT INTO vi_queries AS q(source_id,key,term,origin,priority)
            VALUES(:sid,lower(:term),:term,:origin,:priority)
            ON CONFLICT(source_id,key) DO UPDATE SET due=now(),position=0,pages='{}',
            priority=least(q.priority,excluded.priority),origin=excluded.origin"""),
            dict(
                sid=sid, term=term.strip(), origin=origin, priority=-1 if origin == "control" else 4
            ),
        )


async def source_for(conn, sid):
    source = (
        (await conn.execute(select(sources).where(sources.c.id == sid).with_for_update()))
        .mappings()
        .one()
    )
    validate(source)
    return dict(source)


async def announce(conn, cycle, status, stats, error=None):
    stage = {
        "running": "Дополнение каталога ВИ",
        "queued": "XML принят, дополнение в очереди",
        "succeeded": "Дополнение ВИ завершено",
        "cancelled": "Дополнение ВИ остановлено",
        "superseded": "Очередь передана следующему циклу ВИ",
    }.get(status, STAGE)
    info = dict(
        cycle=str(cycle["id"]),
        stage=stage,
        elapsed_seconds=int(
            await conn.scalar(
                text(
                    "SELECT extract(epoch from clock_timestamp()-created_at) FROM vi_cycles WHERE id=:id"
                ),
                dict(id=cycle["id"]),
            )
        ),
        **stats,
    )
    if error:
        info["error"] = error
    await conn.execute(
        text("""UPDATE operation_log SET details=CAST(:details AS jsonb),result=:status
        WHERE id=(SELECT id FROM operation_log WHERE action='vi_products' AND source_id=:sid
        AND details->>'cycle'=:id ORDER BY id DESC LIMIT 1)"""),
        dict(
            id=str(cycle["id"]),
            sid=cycle["source_id"],
            details=json.dumps(info, default=str),
            status=status,
        ),
    )
