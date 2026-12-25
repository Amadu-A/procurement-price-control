# app/infrastructure/database/vi_adaptive.py
"""Переключение с листьев и донабор непокрытых узлов одного принятого XML."""

import json
from collections import Counter
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import text

from app.application.vi_branches import choose, topology
from app.application.vi_openapi import MOSCOW
from app.application.vi_probes import probe_summary
from app.infrastructure.database.jobs import Conflict, log
from app.infrastructure.database.vi_adaptive_report import checkpoint, folder, write_file
from app.infrastructure.database.vi_coverage import adaptive_coverage
from app.infrastructure.database.vi_plan import signature, tree
from app.infrastructure.database.vi_queue import announce
from app.infrastructure.database.vi_roots import baseline, root_signature
from app.infrastructure.sources.vseinstrumenti.sections import root_nodes

ADAPTIVE = "adaptive/1"


def adaptive_signature(size):
    return f"{ADAPTIVE}:{MOSCOW}:{size}:price"


async def last_plan(conn, cycle, size):
    return (
        (
            await conn.execute(
                text("""SELECT id,status,stats FROM vi_cycles
        WHERE source_id=:sid AND stats->>'mode'='adaptive'
        AND revision=:rev AND stats->>'signature'=:sig ORDER BY created_at DESC LIMIT 1"""),
                dict(sid=cycle["source_id"], rev=cycle["revision"], sig=adaptive_signature(size)),
            )
        )
        .mappings()
        .first()
    )


async def import_matrix(conn, storage, ctx, stats):
    d = folder(storage, ctx["cid"])
    path = d / "matrix.jsonl"
    if not path.exists() or not (d / "complete").exists():
        raise Conflict("Нет завершённой матрицы ВИ")
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    if not rows or len(rows) != int((d / "complete").read_text()):
        raise Conflict("Неполный журнал проб")
    known = {}
    for term, skus in await conn.execute(
        text("""SELECT term,skus FROM vi_pages
        WHERE cycle_id=:cid AND term=ANY(CAST(:terms AS text[]))"""),
        dict(ctx, terms=list({p["term"] for p in rows})),
    ):
        known.setdefault(term, set()).update(skus)
    table, probes = probe_summary(rows, known)
    write_file(d, "probes.csv", table)
    edges = {p["edge"] for p in probes.values() if p["edge"]}
    candidates = [t for t, p in probes.items() if p["edge"] and p["gain_over_union"]]
    stats.update(
        probes=probes,
        edge=next(iter(edges)) if len(edges) == 1 else None,
        desc=bool(candidates),
        controls=[max(candidates, key=lambda t: probes[t]["gain_over_union"])]
        if candidates
        else [],
    )
    retries = d / "retries.jsonl"
    for r in rows + (
        [json.loads(s) for s in retries.read_text().splitlines()] if retries.exists() else []
    ):
        if (
            r["region"] != MOSCOW
            or r["size"] != ctx["size"]
            or r["order_by"] != "price"
            or UUID(r["source"]) != ctx["sid"]
            or UUID(r["snapshot"]) != ctx["snap"]
            or r["revision"] != ctx["rev"]
            or r["direction"] not in ("asc", "desc")
            or r["http"] in (401, 403)
            or r["position"] % ctx["size"]
        ):
            raise Conflict("Параметры проб и плана различаются")
        args = dict(
            ctx,
            term=r["term"],
            side=r["direction"],
            pos=r["position"],
            request=r["request"],
            http=r["http"],
            ts=datetime.fromisoformat(r["observed"]),
            skus=[str(p["sku"]) for p in r["products"]],
        )
        saved = await conn.execute(
            text("""UPDATE vi_requests SET direction=:side,signature=:sig
            WHERE cycle_id=:cid AND term=:term AND position=:pos AND id=:request
            AND status IS NOT DISTINCT FROM CAST(:http AS int)"""),
            args,
        )
        if saved.rowcount != 1:
            raise Conflict("Нет подтверждения HTTP пробы ВИ")
        if r["http"] not in (200, 400, 422):
            continue
        await conn.execute(
            text("""INSERT INTO vi_probes VALUES
            (:cid,:term,:side,:sig,:pos,:http,:ts,:skus)"""),
            args,
        )
        if r["http"] == 200:
            # Ответы ждут именно своего смещения. Ни одна проба не сдвигает курсор.
            await conn.execute(
                text("""INSERT INTO vi_page_cache(cycle_id,term,direction,signature,position,observed,payload)
              VALUES (:cid,:term,:side,:sig,:pos,:ts,CAST(:payload AS jsonb))
              ON CONFLICT(cycle_id,term,direction,signature,position) DO UPDATE
              SET observed=excluded.observed,payload=excluded.payload WHERE vi_page_cache.observed<excluded.observed"""),
                dict(args, payload=json.dumps(r["products"], ensure_ascii=False)),
            )


async def reuse(conn, ctx, stats):
    """Только текущие листья и их корневая проверка. Никаких предыдущих недель при 304."""
    archive = [ctx["base"]]
    archive.extend(
        (
            await conn.execute(
                text("""SELECT id FROM vi_cycles WHERE source_id=:sid
        AND snapshot=:snap AND revision=:rev AND stats->>'fallback'=CAST(:fallback AS text)
        AND stats->>'signature'=:roots AND status IN ('partial','succeeded')"""),
                dict(ctx, fallback=str(ctx["base"]), roots=root_signature(ctx["size"])),
            )
        ).scalars()
    )
    stats["archives"] = list(map(str, archive))
    params = dict(ctx, ids=archive, valid=[signature(ctx["size"]), root_signature(ctx["size"])])
    # Из конкурирующих источников одной фразы берём одну цельную цепочку.
    await conn.execute(
        text("""WITH valid AS (
      SELECT p.*,row_number() OVER(PARTITION BY cycle_id,term ORDER BY position) n
      FROM vi_pages p WHERE cycle_id=ANY(CAST(:ids AS uuid[])) AND direction='asc'
        AND signature=ANY(CAST(:valid AS text[])) AND observed IS NOT NULL AND digest IS NOT NULL
        AND cardinality(skus)=raw_count AND raw_count BETWEEN 0 AND :size
    ), ranked AS (
      SELECT term,cycle_id,row_number() OVER(PARTITION BY term ORDER BY count(*) DESC,max(observed) DESC) rank
      FROM valid GROUP BY term,cycle_id HAVING bool_and(position=(n-1)*:size)
       AND count(*) FILTER(WHERE raw_count<:size)=CASE WHEN max(position) FILTER(WHERE raw_count<:size)=max(position) THEN 1 ELSE 0 END
    ) INSERT INTO vi_pages(cycle_id,term,position,direction,signature,raw_count,origin,observed,digest,skus,branches)
      SELECT :cid,term,position,'asc',:sig,raw_count,'archive',observed,digest,skus,branches
      FROM valid JOIN ranked USING(term,cycle_id) WHERE rank=1"""),
        params,
    )
    await conn.execute(
        text("""INSERT INTO vi_page_cache(cycle_id,term,position,direction,signature,observed,payload)
      SELECT :cid,term,position,'asc',:sig,observed,payload FROM vi_page_cache
      WHERE cycle_id=:base AND direction='asc' AND signature=:leaf"""),
        dict(ctx, leaf=signature(ctx["size"])),
    )
    stats["carried_pages"] = stats["pages"] = await conn.scalar(
        text("SELECT count(*) FROM vi_pages WHERE cycle_id=:cid"), ctx
    )


async def start_adaptive(conn, leaf, storage, size, ident=None, previous=None):
    old = leaf["stats"]
    if leaf["status"] != "paused" or leaf["token"] or old.get("signature") != signature(size):
        raise Conflict("Нужна пауза совместимой очереди листьев")
    rows, counts, info = await tree(conn, leaf, storage, roots=True)
    if old["sha256"] != info.sha256:
        raise Conflict("Изменился исходный XML")
    _, container = root_nodes(rows, counts)
    nodes = topology(rows, counts, container)
    cid = ident or uuid4()
    ctx = dict(
        cid=cid,
        sid=leaf["source_id"],
        snap=leaf["snapshot"],
        base=leaf["id"],
        size=size,
        rev=leaf["revision"],
        sig=adaptive_signature(size),
        region=MOSCOW,
    )
    stats = dict(
        mode="adaptive",
        version=ADAPTIVE,
        signature=ctx["sig"],
        page_size=size,
        region=MOSCOW,
        xml_seconds=old["xml_seconds"],
        xml_rows=old["xml_rows"],
        sha256=info.sha256,
        fallback=str(leaf["id"]),
        linked_job=str(leaf["parent"]) if leaf["parent"] else None,
        nodes=len(nodes),
        remaining=0,
        planned={"category": 0},
        done={"category": 0},
        buckets={"0": 0},
        incomplete=0,
        rejected=0,
        repeated=0,
        pages=0,
        carried_pages=0,
        unique_skus=0,
        xml=0,
        created=0,
        attached=0,
        reactivated=0,
        rechecked=0,
        phase="Выбор ветвей",
        archives=[],
    )
    await conn.execute(
        text("UPDATE vi_cycles SET status='standby',boundary=NULL WHERE id=:base"), ctx
    )
    await announce(conn, leaf, "standby", old)
    await conn.execute(
        text("""INSERT INTO vi_cycles(id,source_id,snapshot,revision,manual,status)
        SELECT :cid,source_id,snapshot,revision,manual,'queued' FROM vi_cycles WHERE id=:base"""),
        ctx,
    )
    await conn.execute(
        text("""INSERT INTO vi_branches(cycle_id,node,parent,term,path,direct_skus,subtree)
        SELECT :cid,node,parent,term,path,direct_skus,subtree FROM jsonb_to_recordset(CAST(:data AS jsonb))
        t(node text,parent text,term text,path text[],direct_skus int,subtree int)"""),
        dict(ctx, data=json.dumps(nodes, ensure_ascii=False)),
    )
    await baseline(conn, ctx)
    await conn.execute(
        text("""INSERT INTO vi_scope
       SELECT :cid,source_item_key,original_payload->>'categoryId',true,false FROM price_list_items
       WHERE price_list_id=:snap AND is_primary ON CONFLICT DO NOTHING"""),
        ctx,
    )
    await conn.execute(
        text("""WITH paths AS (SELECT array_to_string(path,' / ') path_name,min(node) node
        FROM vi_branches WHERE cycle_id=:cid GROUP BY 1 HAVING count(*)=1)
        INSERT INTO vi_scope SELECT :cid,b.sku,p.node,false,true FROM vi_root_baseline b
        JOIN supplier_offers o ON o.id=b.offer_id LEFT JOIN paths p ON p.path_name=o.source_group_path
        WHERE b.cycle_id=:cid AND b.active ON CONFLICT DO NOTHING"""),
        ctx,
    )
    if not previous:
        await reuse(conn, ctx, stats)
        if ident:
            await import_matrix(conn, storage, ctx, stats)
    else:
        stats.update(
            previous=str(previous["id"]),
            desc=previous["stats"].get("desc", False),
            edge=previous["stats"].get("edge"),
        )
    cycle = dict(id=cid, source_id=ctx["sid"], snapshot=ctx["snap"], stats=stats)
    await expand(conn, cycle, stats, storage)
    await conn.execute(
        text("UPDATE vi_cycles SET stats=CAST(:data AS jsonb) WHERE id=:cid"),
        dict(ctx, data=json.dumps(stats)),
    )
    await log(
        conn,
        "vi_products",
        "import" if previous else "operator",
        "queued",
        source_id=ctx["sid"],
        details=dict(cycle=str(cid), stage="Адаптивный план"),
    )
    await announce(conn, cycle, "queued", stats)
    return dict(cycle=cid, status="queued", branches=stats["branches"], pending=stats["remaining"])


async def expand(conn, cycle, stats, storage):
    """Фиксируем следующий уровень только после публикации всей предыдущей очереди."""
    ctx = dict(
        cid=cycle["id"], sid=cycle["source_id"], sig=stats["signature"], size=stats["page_size"]
    )
    nodes = (
        (await conn.execute(text("SELECT * FROM vi_branches WHERE cycle_id=:cid"), ctx))
        .mappings()
        .all()
    )
    direct, hits = await adaptive_coverage(conn, cycle, stats)
    existing = {
        (q.term, q.direction): q.outcome
        for q in await conn.execute(
            text("""
        SELECT term,direction,outcome FROM vi_queries WHERE plan_id=:cid"""),
            ctx,
        )
    }
    streams = dict(existing)
    prefixes = {}
    carried = {}
    if not stats.get("round"):
        for r in await conn.execute(
            text("""SELECT term, count(*) n,sum(raw_count) total,
            array_agg(digest ORDER BY position) digests, min(raw_count) shortest
            FROM vi_pages WHERE cycle_id=:cid AND origin='archive' GROUP BY term"""),
            ctx,
        ):
            key = r.term, "asc"
            carried[key] = r.n
            if r.shortest < ctx["size"]:
                streams[key] = (
                    "visible_edge"
                    if r.total == stats.get("edge")
                    else "checked"
                    if r.total
                    else "empty"
                )
            elif len(set(r.digests)) < r.n:
                streams[key] = "repeated"
            else:
                prefixes[key] = r.digests
        for term, side in prefixes:
            streams[term, side] = None
        # Не повторяем отказ поставщика на уже проверенном смещении старого плана.
        for term, outcome in await conn.execute(
            text("""SELECT term,outcome FROM vi_queries
            WHERE plan_id=ANY(CAST(:ids AS uuid[])) AND outcome IN ('http_400','http_422','repeated')"""),
            dict(ids=[UUID(i) for i in stats["archives"]]),
        ):
            streams[term, "asc"] = outcome
    memory = {}
    if stats.get("previous"):
        memory = dict(
            (
                await conn.execute(
                    text("""SELECT n.node,p.metrics FROM vi_branches n JOIN vi_branches p
         ON p.cycle_id=:old AND p.node=n.node AND p.path=n.path AND p.subtree=n.subtree
         WHERE n.cycle_id=:cid"""),
                    dict(ctx, old=UUID(stats["previous"])),
                )
            ).all()
        )
    decisions, plan = choose(nodes, direct, hits, streams, stats, memory)
    if not stats.get("round"):
        # Обе полные малые пробы публикуются из кеша. Пробелов в них нет.
        for r in await conn.execute(
            text("""SELECT term,direction FROM vi_probes WHERE cycle_id=:cid AND http=200
            GROUP BY term,direction HAVING max(position)=(count(*)-1)*:size AND
            max(position) FILTER(WHERE cardinality(skus)<:size)=max(position) AND sum(cardinality(skus))>0"""),
            ctx,
        ):
            if (r.term, r.direction) in streams and streams[r.term, r.direction] in (
                "checked",
                "empty",
            ):
                # Для полного непрерывного контроля используем более свежую пару.
                # Прежний журнал остаётся в исходном цикле и в метриках проб.
                removed = await conn.execute(
                    text("""DELETE FROM vi_pages WHERE cycle_id=:cid AND term=:term
                      AND direction=:side AND origin='archive'"""),
                    dict(ctx, term=r.term, side=r.direction),
                )
                stats["carried_pages"] -= removed.rowcount
                stats["pages"] -= removed.rowcount
                streams.pop((r.term, r.direction))
                carried.pop((r.term, r.direction), None)
            if (r.term, r.direction) not in streams:
                plan[r.term, r.direction] = -1
        for key in prefixes:
            if not streams[key]:
                plan[key] = 0
    # Для прежних предложений без уникального пути годится только доказанная фраза дерева.
    if stats.get("unlinked", {}).get("lost"):
        for (term,) in await conn.execute(
            text("""SELECT DISTINCT r.term FROM vi_union u
           JOIN vi_results r ON r.sku=u.sku JOIN vi_cycles c ON c.id=r.cycle_id
           WHERE u.active AND NOT u.confirmed AND u.node IS NULL AND c.source_id=:sid
           AND r.outcome IN ('created','attached','reactivated','rechecked')
           AND EXISTS(SELECT FROM vi_branches b WHERE b.cycle_id=:cid AND b.term=r.term)"""),
            ctx,
        ):
            if (term, "asc") not in streams:
                plan[term, "asc"] = 2
    tasks = []
    for t, side in (set(plan) | set(streams)) - set(existing):
        if (t, side) in existing:
            continue
        outcome = streams.get((t, side))
        pages = prefixes.get((t, side), [])
        tasks.append(
            dict(
                term=t,
                direction=side,
                outcome=outcome,
                priority=plan.get((t, side), 1),
                pages=pages,
                n=carried.get((t, side), len(pages)),
            )
        )
    if tasks:
        await conn.execute(
            text("""INSERT INTO vi_queries(source_id,key,term,origin,priority,plan_id,bucket,
            direction,signature,cycle_id,position,requests,carried_pages,pages,outcome)
            SELECT :sid,concat('adaptive/',CAST(CAST(:cid AS uuid) AS text),'/',direction,'/',term),
            term,'adaptive',priority,:cid,0,direction,:sig,CASE WHEN outcome IS NOT NULL THEN CAST(:cid AS uuid) END,
            n*:size,n,n,pages,outcome FROM jsonb_to_recordset(CAST(:tasks AS jsonb)) q(term text,
            direction text,priority int,pages text[],n int,outcome text)"""),
            dict(ctx, tasks=json.dumps(tasks)),
        )
    await conn.execute(
        text("""UPDATE vi_branches b SET state=t.state,reason=t.reason,metrics=t.metrics
        FROM jsonb_to_recordset(CAST(:decisions AS jsonb)) t(node text,state text,reason text,metrics jsonb)
        WHERE b.cycle_id=:cid AND b.node=t.node"""),
        dict(ctx, decisions=json.dumps(list(decisions.values()), ensure_ascii=False)),
    )
    n, remaining, done, partial = (
        await conn.execute(
            text("""SELECT count(*),
        count(*) FILTER(WHERE cycle_id IS DISTINCT FROM plan_id),
        count(*) FILTER(WHERE outcome IN ('empty','checked')),
        count(*) FILTER(WHERE outcome NOT IN ('empty','checked')) FROM vi_queries WHERE plan_id=:cid"""),
            ctx,
        )
    ).one()
    stats.update(
        round=stats.get("round", 0) + 1,
        remaining=remaining,
        buckets={"0": remaining},
        planned={"category": n},
        done={"category": done},
        incomplete=partial,
        branches=dict(Counter(r["state"] for r in decisions.values())),
        phase="Адаптивный обход",
        expanded=not remaining,
    )
    stats.pop("eta_hours", None)
    await checkpoint(conn, cycle, stats, storage)
    return bool(remaining)
