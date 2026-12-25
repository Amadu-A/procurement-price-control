# app/infrastructure/database/vi_plan.py
"""Атомарный план по шапке одного принятого архива ВИ."""

import asyncio
import json
from collections import Counter

from sqlalchemy import text

from app.application.vi_openapi import MOSCOW
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.sources.vseinstrumenti.sections import leaves, read_sections

VERSION = "leaves/1"


def signature(size):
    return f"{VERSION}:{MOSCOW}:{size}:asc:price"


async def tree(conn, cycle, storage, *, roots=False):
    ctx = dict(sid=cycle["source_id"], snap=cycle["snapshot"], parent=cycle["parent"])
    info = (
        await conn.execute(
            text("""SELECT p.path,p.sha256,p.summary->>'product_rows' n,
       extract(epoch FROM j.finished_at-j.started_at) seconds FROM price_lists p
       LEFT JOIN processing_jobs j ON j.id=:parent
       WHERE p.id=:snap AND p.source_id=:sid AND p.is_current AND p.accepted_at IS NOT NULL"""),
            ctx,
        )
    ).one()
    rows = await asyncio.to_thread(read_sections, storage.path(info.path))
    counts = dict(
        (
            await conn.execute(
                text("""SELECT original_payload->>'categoryId',count(DISTINCT source_item_key)
       FROM price_list_items WHERE price_list_id=:snap AND is_primary GROUP BY 1"""),
                ctx,
            )
        ).all()
    )
    return rows, counts if roots else leaves(rows, counts), info


# У старого обработчика счётчик requests рос в той же транзакции, что публикация
# и смещение. По достижении собственного предела он обнулял position. Продолжаем
# именно за последней полной страницей. Отказ поставщика остаётся неполной фразой.
_BUILD = """
WITH groups AS (
 SELECT term,sum(direct_skus) n FROM vi_leaves WHERE cycle_id=:cid GROUP BY term
), levels AS (
 SELECT term, CASE WHEN n=0 THEN 0 WHEN n<40 THEN 1 WHEN n<400 THEN 2 ELSE 3 END b FROM groups
), ordered AS (
 SELECT term,b,row_number() OVER(PARTITION BY b ORDER BY md5(term),term) seq FROM levels
), prior AS (
 SELECT q.term,bool_or((q.cycle_id IS DISTINCT FROM q.plan_id OR
 q.outcome NOT IN ('checked','empty')) AND c.status IN ('superseded','partial')) pending
 FROM vi_queries q JOIN vi_cycles c ON c.id=q.plan_id WHERE c.id=(
 SELECT id FROM vi_cycles WHERE source_id=:sid AND created_at<:start AND stats ? 'planned' AND coalesce(stats->>'mode','') NOT IN ('roots','adaptive')
 ORDER BY created_at DESC LIMIT 1) AND q.origin='category' GROUP BY q.term
), carry AS (
 SELECT o.*,q.requests,q.pages,q.checked_at,q.outcome,q.cycle_id,
 q.cycle_id=:cid AND q.outcome IN ('checked','empty','http_400','http_422','repeated') AS closed,
 p.pending FROM ordered o LEFT JOIN prior p ON p.term=o.term
 LEFT JOIN vi_queries q ON :compatible AND q.source_id=:sid AND q.retired_by=:cid
 AND q.origin='category' AND q.term=o.term AND q.key='section:'||lower(o.term)
 AND q.requests>0 AND q.checked_at>=:start AND (
    (q.cycle_id=:cid AND q.outcome IN ('checked','empty','truncated','http_400','http_422','repeated'))
    OR (q.cycle_id IS DISTINCT FROM :cid AND q.position=q.requests*:size
    AND cardinality(q.pages)=q.requests))
)
INSERT INTO vi_queries(source_id,key,term,origin,priority,plan_id,bucket,
 direction,signature,position,pages,cycle_id,requests,carried_pages,outcome,checked_at)
SELECT :sid,'leaf:'||CAST(CAST(:cid AS uuid) AS text)||':'||term,term,'category',
 CASE WHEN term=:first THEN -3 WHEN requests>0 AND NOT coalesce(closed,false) AND outcome IS DISTINCT FROM 'truncated' THEN -2
 WHEN pending THEN -1 WHEN outcome='truncated' THEN least(seq,30000)
 ELSE least(seq,30000) END,:cid,b,'asc',:sig,
 CASE WHEN closed AND outcome IN ('checked','empty') THEN 0
 WHEN outcome='repeated' THEN (requests-1)*:size ELSE coalesce(requests,0)*:size END,
 coalesce(pages,'{}'),CASE WHEN closed THEN cycle_id END,coalesce(requests,0),coalesce(requests,0),
 CASE WHEN closed THEN outcome END,checked_at
FROM carry
"""


async def seed(conn, cycle, storage, size, first=None):
    if cycle["stats"].get("version") == VERSION:
        return cycle["stats"]
    if cycle["previous_plan"] is not None:
        raise Conflict("Уже выполнен возврат плана ВИ. Требуется отдельный цикл")
    rows, nodes, info = await tree(conn, cycle, storage)
    if first and first not in {node["term"] for node in nodes}:
        raise Conflict("Приоритет разрешён только для точного имени листа")
    old = cycle["stats"]
    compatible = old.get("weekly") is True and old.get("page_size") == size
    ctx = dict(
        sid=cycle["source_id"],
        cid=cycle["id"],
        start=cycle["created_at"],
        size=size,
        first=first,
        compatible=compatible,
        sig=signature(size),
    )
    if old:
        await conn.execute(text("""UPDATE vi_cycles SET previous_plan=stats WHERE id=:cid"""), ctx)
    await conn.execute(
        text("""UPDATE vi_queries SET retired_by=:cid,plan_id=NULL
        WHERE source_id=:sid AND plan_id=:cid"""),
        ctx,
    )
    await conn.execute(
        text("""INSERT INTO vi_leaves(cycle_id,node,parent,path,term,direct_skus)
       SELECT :cid,node,parent,path,term,direct_skus FROM jsonb_to_recordset(CAST(:data AS jsonb))
       AS t(node text,parent text,path text[],term text,direct_skus int)"""),
        dict(cid=cycle["id"], data=json.dumps(nodes, ensure_ascii=False)),
    )
    await conn.execute(text(_BUILD), ctx)
    # Не подставляем вымышленные SKU и длину последней страницы, которых не было в журнале 0021.
    await conn.execute(
        text("""INSERT INTO vi_pages(cycle_id,term,position,raw_count,origin,digest)
       SELECT :cid,q.term,(n-1)*:size,CASE WHEN n<carried_pages OR
           outcome IS NULL OR outcome NOT IN ('checked','empty') THEN :size
           WHEN outcome='empty' THEN 0 END,'legacy',pages[n]
       FROM vi_queries q CROSS JOIN LATERAL generate_series(1,carried_pages) n
       WHERE q.plan_id=:cid"""),
        ctx,
    )
    if compatible:
        await conn.execute(
            text("""UPDATE vi_page_cache SET signature=:sig,direction='asc'
            WHERE cycle_id=:cid AND signature='unknown' AND observed>=:start
            AND position%:size=0 AND jsonb_array_length(payload)<=:size"""),
            dict(ctx, sig=signature(size)),
        )
    groups = (
        await conn.execute(
            text("""SELECT term,bucket,carried_pages,cycle_id,outcome
            FROM vi_queries WHERE plan_id=:cid"""),
            ctx,
        )
    ).all()
    if not groups or len(groups) != len({r["term"] for r in nodes}):
        raise Conflict("Нарушена полнота очереди конечных категорий")
    completed = sum(g.outcome in ("checked", "empty") for g in groups)
    rejected = sum(g.outcome in ("http_400", "http_422") for g in groups)
    repeated = sum(g.outcome == "repeated" for g in groups)
    carried = sum(g.carried_pages for g in groups)
    counts = (
        dict(
            (
                await conn.execute(
                    text("""SELECT outcome,count(*) FROM vi_results
       WHERE cycle_id=:cid GROUP BY outcome"""),
                    ctx,
                )
            ).all()
        )
        if old
        else {}
    )
    return dict(
        version=VERSION,
        signature=signature(size),
        page_size=size,
        region=MOSCOW,
        xml_seconds=int(info.seconds or 0),
        xml_rows=int(info.n or 0),
        sha256=info.sha256,
        nodes=len(rows),
        parents=len(rows) - len(nodes),
        leaves=len(nodes),
        empty_leaves=sum(not n["direct_skus"] for n in nodes),
        planned={"category": len(groups)},
        done={"category": completed},
        remaining=len(groups) - completed - rejected - repeated,
        incomplete=rejected + repeated,
        rejected=rejected,
        repeated=repeated,
        pages=carried,
        carried_pages=carried,
        prior_pages=old.get("pages", 0),
        prior_cached=old.get("cached_pages", 0),
        buckets=dict(Counter(str(g.bucket) for g in groups if not g.cycle_id)),
        unique_skus=sum(
            n for k, n in counts.items() if k not in ("no_exact", "repeated", "truncated")
        ),
        **{k: counts.get(k, 0) for k in ("xml", "created", "attached", "reactivated", "rechecked")},
    )


async def restore_plan(conn, cycle):
    """Только на паузе. Публикации и наблюдения не откатываются вместе с планом."""
    if not cycle["previous_plan"] or cycle["stats"].get("version") != VERSION:
        raise Conflict("Нет сохранённого плана для возврата")
    ctx = dict(cid=cycle["id"])
    await conn.execute(text("""UPDATE vi_queries SET plan_id=NULL WHERE plan_id=:cid"""), ctx)
    await conn.execute(
        text("""UPDATE vi_queries SET plan_id=:cid,retired_by=NULL WHERE retired_by=:cid"""), ctx
    )
    return cycle["previous_plan"]
