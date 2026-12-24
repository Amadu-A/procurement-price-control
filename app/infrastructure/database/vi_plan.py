# app/infrastructure/database/vi_plan.py
"""План одного снимка ВИ. Текст рубрики общий для всех её одноимённых ветвей."""

import asyncio
import json
from itertools import batched

from sqlalchemy import text

from app.infrastructure.sources.vseinstrumenti.sections import read_sections

# Отдельные ключи запроса для SKU и MPN. Цифры не определяют роль поля.
ARTICLES = """
WITH candidates AS (
 SELECT o.product_id, btrim(a.code) code,CASE
 WHEN src.adapter='santech' AND lower(o.original_brand) IN ('era','эра') THEN 4
 WHEN src.adapter='santech' THEN 5 ELSE 6 END AS priority
 FROM supplier_offers o JOIN supplier_sources src ON src.id=o.source_id
 JOIN suppliers s ON s.id=o.supplier_id JOIN products p ON p.id=o.product_id
 CROSS JOIN LATERAL (VALUES(o.mpn_raw,true),(o.supplier_article,false)) a(code,mpn)
 WHERE s.archived_at IS NULL AND p.archived_at IS NULL AND o.supplier_id<>:seller
 AND o.current_version_id IS NOT NULL AND o.is_available_in_source
 AND a.code IS NOT NULL AND length(btrim(a.code)) BETWEEN 1 AND 90
 AND btrim(a.code) IS DISTINCT FROM btrim(o.ens_number)
 AND btrim(a.code) IS DISTINCT FROM btrim(o.jde_number)
 AND (nullif(btrim(o.original_brand),'') IS NOT NULL OR nullif(btrim(o.original_manufacturer),'') IS NOT NULL)
 AND a.code !~ '[[:cntrl:]]|://|@'
 AND (a.mpn OR btrim(a.code) IS DISTINCT FROM btrim(o.sku))
 AND ((btrim(a.code) ~ '^[0-9]+$' AND
  (a.mpn OR src.adapter='santech' OR src.config->>'parser'='imp_pumps'))
  OR (length(btrim(a.code))>=4 AND a.code ~ '[0-9]' AND a.code ~ '[a-zA-Zа-яА-Я]'))
 AND NOT EXISTS (SELECT FROM supplier_offers v WHERE v.source_id=:sid
     AND v.product_id=o.product_id AND v.is_available_in_source AND v.vi_state IS NULL)
), grouped AS (
 SELECT lower(code) codekey,min(code) term,min(priority) pr,array_agg(DISTINCT product_id) targets
 FROM candidates GROUP BY lower(code))
INSERT INTO vi_queries AS q(source_id,key,term,origin,priority,targets,plan_id)
SELECT :sid,'mpn:'||codekey,term,'article',pr,targets,:cid FROM grouped
ON CONFLICT(source_id,key) DO UPDATE SET plan_id=:cid,targets=excluded.targets,priority=excluded.priority,
    requests=0,attempts=0
WHERE q.plan_id IS DISTINCT FROM :cid
"""

# Обе части составного ключа обязательны. До первого ANALYZE нового
# plan_id PostgreSQL может сканировать всю очередь для каждого артикула.
GROUP_EQUIVALENT = """
UPDATE vi_queries a SET plan_id=NULL
WHERE a.plan_id=:cid AND a.source_id=:sid AND a.origin IN ('article','discovery')
  AND a.plan_id=(SELECT s.plan_id FROM vi_queries s
      WHERE s.source_id=a.source_id AND s.key='section:'||lower(a.term) AND s.origin='category')
"""

EXACT = """
INSERT INTO vi_queries AS q(source_id,key,term,origin,priority,plan_id)
SELECT :sid,o.source_item_key,o.source_item_key,
 CASE WHEN o.is_available_in_source THEN 'extra' ELSE 'lost' END,
 CASE WHEN o.is_available_in_source THEN 2 ELSE 3 END,:cid
FROM supplier_offers o LEFT JOIN vi_queries prev ON prev.source_id=o.source_id AND prev.key=o.source_item_key
WHERE o.source_id=:sid AND o.vi_state IS NOT NULL AND o.source_item_key ~ '^[0-9]{1,18}$'
 AND (o.is_available_in_source OR prev.carry OR o.vi_state->>'check_required'='true'
      OR o.vi_state->>'status'='expired')
ON CONFLICT(source_id,key) DO UPDATE SET plan_id=:cid,
 origin=CASE WHEN q.origin='control' THEN q.origin ELSE excluded.origin END,
 priority=excluded.priority,requests=0,attempts=0
WHERE q.plan_id IS DISTINCT FROM :cid
"""

# Результат HTTP не используется как признак идентичности. Охват артикула
# доказан, только если все исходные карточки уже имеют предложение ВИ.
_COVERED = """NOT EXISTS(
 SELECT FROM unnest({targets}) p(id)
 WHERE NOT EXISTS(
 SELECT FROM supplier_offers o WHERE o.product_id=p.id AND o.source_id=:sid
 AND o.is_available_in_source AND (o.vi_state IS NULL OR
 (o.vi_state->>'unconfirmed' IS DISTINCT FROM 'true' AND EXISTS(
 SELECT FROM vi_results r WHERE r.cycle_id=:cid AND r.sku=o.source_item_key
 AND r.outcome IN ('created','attached','rechecked','reactivated','xml'))))))"""
COVERED = "SELECT " + _COVERED.format(targets="CAST(:targets AS uuid[])")
_SETTLE = """
UPDATE vi_queries q SET cycle_id=:cid,outcome='already_checked',
 attempts=0,checked_at=clock_timestamp(),carry=false
WHERE q.source_id=:sid AND q.plan_id=:cid AND q.cycle_id IS DISTINCT FROM q.plan_id
 AND q.position=0 AND (
  (q.origin IN ('lost','extra','control') AND EXISTS (
    SELECT FROM vi_results r WHERE r.cycle_id=:cid AND r.sku=q.term
    AND r.outcome IN ('xml','attached','reactivated','created','rechecked','unavailable')))
  OR (q.origin='article' AND cardinality(q.targets)>0 AND {covered}))
""".format(covered=_COVERED.format(targets="q.targets"))


async def settle(conn, cycle, stats, page=None):
    """Снимаем подтверждённые цели без HTTP. Ключ лишь сужает набор проверяемых карточек."""
    ctx = dict(sid=cycle["source_id"], cid=cycle["id"])
    query = _SETTLE
    if page is not None:
        if not page:
            return
        keys = set(page)
        for raw in page.values():
            code = (raw or {}).get("productCode")
            if isinstance(code, str) and code.strip() and "\x00" not in code:
                keys.add("mpn:" + code.strip().lower())
        ctx["keys"] = list(keys)
        query += " AND q.key=ANY(CAST(:keys AS text[]))"
    closed = await conn.execute(text(query + " RETURNING origin,term"), ctx)
    for origin, term in closed:
        stats["done"][origin] = stats["done"].get(origin, 0) + 1
        stats["saved_requests"] = stats.get("saved_requests", 0) + 1
        if origin == "article" and term.isdigit():
            stats["numeric_saved"] = stats.get("numeric_saved", 0) + 1


async def remember_sections(conn, sid, snap, sections, origin):
    new = []
    for group in batched(sections, 1000):
        names = await conn.scalars(
            text("""
          INSERT INTO vi_sections(source_id,origin,node,parent,path,snapshot)
          SELECT :sid,:origin,x.node,x.parent,x.path,:snap
          FROM jsonb_to_recordset(CAST(:rows AS jsonb)) x(node text,parent text,path text[])
          ON CONFLICT DO NOTHING RETURNING path[cardinality(path)]"""),
            dict(sid=sid, snap=snap, origin=origin, rows=json.dumps(group, ensure_ascii=False)),
        )
        new.extend(names)
    return new


async def breadcrumbs(conn, cycle, page):
    paths = set()
    for item in page:
        parts = item.get("breadcrumbs")
        if not isinstance(parts, list) or len(parts) > 100:
            continue
        path = ()
        for part in parts:
            if not isinstance(part, str) or not part.strip() or len(part) > 240 or "\x00" in part:
                break
            path += (part.strip(),)
            paths.add(path)
    if not paths:
        return 0
    names = await remember_sections(
        conn, cycle["source_id"], cycle["snapshot"], [dict(path=p) for p in paths], "products"
    )
    if not names:
        return 0
    inserted = await conn.execute(
        text("""
      INSERT INTO vi_queries AS q(source_id,key,term,origin,priority,plan_id)
      SELECT :sid,'section:'||lower(name),min(name),'category',1,:cid
      FROM unnest(CAST(:names AS text[])) t(name) GROUP BY lower(name)
      ON CONFLICT(source_id,key) DO UPDATE SET plan_id=:cid,requests=0
      WHERE q.plan_id IS DISTINCT FROM :cid"""),
        dict(sid=cycle["source_id"], names=names, cid=cycle["id"]),
    )
    return inserted.rowcount


async def load_sections(conn, cycle, storage):
    sid = cycle["source_id"]
    archives = await conn.execute(
        text("""SELECT id,path FROM price_lists
       WHERE source_id=:sid AND accepted_at IS NOT NULL AND path IS NOT NULL
       ORDER BY accepted_at"""),
        dict(sid=sid),
    )
    for snap, rel in archives:
        path = storage.path(rel)
        if path.is_file():
            rows = await asyncio.to_thread(read_sections, path)
            await remember_sections(conn, sid, snap, rows, "xml")
    # Пути ранее опубликованных дополнений не обязаны быть в XML.
    await conn.execute(
        text("""
        INSERT INTO vi_sections(source_id,origin,path,snapshot)
        SELECT DISTINCT source_id,'products',string_to_array(source_group_path,' / '),CAST(:snap AS uuid)
        FROM supplier_offers WHERE source_id=:sid AND vi_state->>'source'='products'
        AND nullif(source_group_path,'') IS NOT NULL
        ON CONFLICT DO NOTHING"""),
        dict(sid=sid, snap=cycle["snapshot"]),
    )
    await conn.execute(
        text("""
        INSERT INTO vi_queries AS q(source_id,key,term,origin,priority,plan_id)
        SELECT :sid,'section:'||lower(label),min(label),'category',1,:cid
        FROM vi_sections CROSS JOIN LATERAL unnest(path) label
        WHERE source_id=:sid AND length(btrim(label)) BETWEEN 1 AND 240 GROUP BY lower(label)
        ON CONFLICT(source_id,key) DO UPDATE SET plan_id=:cid,requests=0,attempts=0
        WHERE q.plan_id IS DISTINCT FROM :cid"""),
        dict(sid=sid, cid=cycle["id"]),
    )


async def pending(conn, cid):
    return dict(
        (
            await conn.execute(
                text("""SELECT origin,count(*) FROM vi_queries
          WHERE plan_id=:cid AND cycle_id IS DISTINCT FROM plan_id GROUP BY origin"""),
                dict(cid=cid),
            )
        ).all()
    )


async def seed(conn, cycle, storage):
    sid = cycle["source_id"]
    ctx = dict(sid=sid, cid=cycle["id"], snap=cycle["snapshot"])
    # Для первого включения по уже принятому архиву восстанавливаем только
    # реальную разницу с предыдущим XML, без индивидуального обхода истории.
    if not await conn.scalar(
        text("""SELECT EXISTS(SELECT FROM vi_cycles
        WHERE source_id=:sid AND stats ? 'planned')"""),
        ctx,
    ):
        await conn.execute(
            text("""WITH prior AS (
          SELECT id FROM price_lists WHERE source_id=:sid AND NOT is_current
          AND accepted_at IS NOT NULL ORDER BY accepted_at DESC LIMIT 1)
          UPDATE supplier_offers o SET vi_state=jsonb_build_object('source','xml','status','pending',
                'check_required',true,'effective_quantity','0')
          FROM prior p,price_list_items i WHERE i.price_list_id=p.id AND i.offer_id=o.id AND i.is_primary
          AND o.source_id=:sid AND NOT o.is_available_in_source AND o.vi_state IS NULL"""),
            ctx,
        )
    await load_sections(conn, cycle, storage)
    await conn.execute(text(EXACT), ctx)
    await conn.execute(
        text("""UPDATE vi_queries SET plan_id=:cid,priority=2
         WHERE source_id=:sid AND carry AND origin='control'"""),
        ctx,
    )
    seller = await conn.scalar(text("SELECT supplier_id FROM supplier_sources WHERE id=:sid"), ctx)
    await conn.execute(text(ARTICLES), dict(ctx, seller=seller))
    # При наличии полного ответа рубрики отдельный идентичный текстовый поиск не нужен.
    await conn.execute(
        text(GROUP_EQUIVALENT),
        ctx,
    )
    # Свежие пробы при переходе используем первыми. Ранее закрытые запросы
    # текущего снимка не тратят второй HTTP.
    await conn.execute(
        text("""UPDATE vi_queries q SET priority=0 WHERE q.plan_id=:cid AND origin='category' AND EXISTS
        (SELECT FROM vi_page_cache p WHERE p.cycle_id=:cid AND p.term=q.term AND p.position=q.position)"""),
        ctx,
    )
    stats = cycle["stats"]
    if stats.get("planned"):
        stats["previous_done"] = stats.get("done", {})
        stats["prior_pages"] = stats["pages"]
        stats["rows"] = await conn.scalar(
            text("SELECT count(*) FROM vi_results WHERE cycle_id=:cid"), ctx
        )
    stats.update(
        weekly=True,
        planned=await pending(conn, cycle["id"]),
        done={},
        pages=stats.get("pages", 0),
        numeric=await conn.scalar(
            text("""SELECT count(*) FROM vi_queries
        WHERE plan_id=:cid AND origin='article' AND term ~ '^[0-9]+$'"""),
            ctx,
        ),
    )
    stats.update(remaining=sum(stats["planned"].values()))
    stats.pop("last_started", None)
    stats.pop("seconds_per_page", None)
    stats.pop("eta_hours", None)
    return stats


async def covered(conn, cycle, task):
    ctx = dict(sid=cycle["source_id"], cid=cycle["id"], term=task["term"])
    if task["position"] or task["origin"] in ("category", "discovery"):
        return False
    if task["origin"] == "article":
        return bool(
            task["targets"] and await conn.scalar(text(COVERED), dict(ctx, targets=task["targets"]))
        )
    return await conn.scalar(
        text("""SELECT EXISTS(
        SELECT FROM vi_results WHERE cycle_id=:cid AND sku=:term
        AND outcome IN ('xml','attached','reactivated','created','rechecked','unavailable')
        UNION ALL SELECT FROM supplier_offers WHERE source_id=:sid AND source_item_key=:term
        AND is_available_in_source AND vi_state IS NULL)"""),
        ctx,
    )
