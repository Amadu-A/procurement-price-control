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


async def signal(conn, sid, cycle, terms, origin):
    import re

    for term in dict.fromkeys(terms):
        if (
            not term.strip()
            or len(term) > 120
            or (origin == "control" and not re.fullmatch("[0-9]{1,18}", term))
        ):
            raise Conflict("Недопустимый поисковый запрос ВИ")
        await conn.execute(
            text("""INSERT INTO vi_queries AS q(source_id,key,term,origin,priority,plan_id)
            VALUES(:sid,lower(:term),:term,:origin,:priority,:cid)
            ON CONFLICT(source_id,key) DO UPDATE SET plan_id=:cid,
            priority=excluded.priority,origin=excluded.origin,requests=0
            WHERE q.plan_id IS DISTINCT FROM :cid"""),
            dict(
                sid=sid,
                cid=cycle,
                term=term.strip(),
                origin=origin,
                priority=2 if origin == "control" else 1,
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
        "running": stats.get("phase", "Подготовка плана ВИ"),
        "queued": "XML принят, дополнение в очереди",
        "succeeded": "Каталог ВИ обновлён",
        "partial": "Обновление ВИ завершено с неполным покрытием",
        "paused": "Обновление ВИ приостановлено",
        "cancelled": "Дополнение ВИ остановлено",
        "superseded": "Очередь передана следующему циклу ВИ",
    }.get(status, STAGE)
    info = dict(
        work_status=status,
        cycle=str(cycle["id"]),
        stage=stage,
        elapsed_seconds=int(
            await conn.scalar(
                text(
                    "SELECT extract(epoch from clock_timestamp()-created_at) FROM vi_cycles WHERE id=:id"
                ),
                dict(id=cycle["id"]),
            )
        )
        + (stats.get("xml_seconds") or 0),
        **stats,
    )
    if error:
        info["error"] = error
    if cycle.get("parent"):
        await conn.execute(
            text("""UPDATE processing_jobs SET progress=jsonb_set(progress,'{vi}',CAST(:data AS jsonb))
          WHERE id=:parent AND progress->>'products_cycle'=:cid"""),
            dict(parent=cycle["parent"], cid=str(cycle["id"]), data=json.dumps(info, default=str)),
        )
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
