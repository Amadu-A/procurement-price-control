# app/infrastructure/database/vi_roots.py
"""Атомарная передача одного слота ВИ корням и возврат сохранённого плана."""

import json
from uuid import UUID, uuid4

from sqlalchemy import text

from app.application.vi_openapi import MOSCOW
from app.infrastructure.database.jobs import Conflict, log
from app.infrastructure.database.vi_plan import VERSION, signature, tree
from app.infrastructure.database.vi_queue import announce
from app.infrastructure.sources.vseinstrumenti.sections import root_nodes

ROOT_VERSION = "roots/1"


def root_signature(size):
    return f"{ROOT_VERSION}:{MOSCOW}:{size}:asc:price"


async def approved(conn, cycle, size):
    # Прерванная проверка не наследует положительное решение другой недели.
    return await conn.scalar(
        text("""SELECT status='succeeded' AND stats->>'decision'='roots'
      AND stats->>'signature'=:sig AND revision=:rev FROM vi_cycles
      WHERE source_id=:sid AND stats->>'mode'='roots' ORDER BY created_at DESC LIMIT 1"""),
        dict(sid=cycle["source_id"], rev=cycle["revision"], sig=root_signature(size)),
    )


async def start_roots(conn, leaf, storage, size, *, ident=None, weekly=False):
    """Источник и строка прежнего плана заблокированы вызывающим кодом до commit."""
    old = leaf["stats"]
    if (
        leaf["status"] != "paused"
        or leaf["token"]
        or old.get("version") != VERSION
        or old.get("signature") != signature(size)
    ):
        raise Conflict("Требуется пауза плана листьев с теми же параметрами ВИ")
    rows, counts, info = await tree(conn, leaf, storage, roots=True)
    if old["sha256"] != info.sha256:
        raise Conflict("Изменился архив для сверки ВИ")
    nodes, container = root_nodes(rows, counts)
    ctx = dict(sid=leaf["source_id"], base=leaf["id"], cid=ident or uuid4(), region=MOSCOW)
    stats = dict(
        mode="roots",
        version=ROOT_VERSION,
        signature=root_signature(size),
        page_size=size,
        fallback=str(leaf["id"]),
        linked_job=str(leaf["parent"]) if leaf["parent"] else None,
        weekly=weekly,
        region=MOSCOW,
        xml_seconds=old["xml_seconds"],
        xml_rows=old["xml_rows"],
        sha256=info.sha256,
        nodes=len(rows),
        container=container,
        roots=sum(x["node"] == x["root"] for x in nodes),
        unlinked=sum(counts.values()) - sum(n["direct_skus"] for n in nodes),
        planned={"category": len({n["term"] for n in nodes})},
        done={"category": 0},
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
        phase="Главные категории",
    )
    stats["remaining"] = stats["planned"]["category"]
    stats["buckets"] = {"0": stats["remaining"]}
    await conn.execute(
        text("UPDATE vi_cycles SET status='standby',boundary=NULL WHERE id=:base"), ctx
    )
    await announce(conn, leaf, "standby", old)
    status = "queued" if weekly else "paused"
    await conn.execute(
        text("""INSERT INTO vi_cycles(id,source_id,snapshot,revision,manual,status,stats)
       SELECT :cid,source_id,snapshot,revision,manual,:state,CAST(:stats AS jsonb)
       FROM vi_cycles WHERE id=:base"""),
        dict(ctx, state=status, stats=json.dumps(stats)),
    )
    await conn.execute(
        text("""INSERT INTO vi_root_nodes
       SELECT :cid,node,parent,root,term,branch,leaf,direct_skus
       FROM jsonb_to_recordset(CAST(:data AS jsonb)) AS
       n(node text,parent text,root text,term text,branch text,leaf boolean,direct_skus int)"""),
        dict(ctx, data=json.dumps(nodes, ensure_ascii=False)),
    )
    await conn.execute(
        text("""INSERT INTO vi_queries(source_id,key,term,origin,priority,plan_id,bucket,direction,signature)
       SELECT DISTINCT CAST(:sid AS uuid),'root:'||CAST(CAST(:cid AS uuid) AS text)||':'||term,
       term,'root',0,CAST(:cid AS uuid),0,'asc',:sign FROM vi_root_nodes WHERE cycle_id=:cid"""),
        dict(ctx, sign=stats["signature"]),
    )
    await baseline(conn, ctx)
    await log(
        conn,
        "vi_products",
        "import" if weekly else "operator",
        status,
        source_id=ctx["sid"],
        details=dict(cycle=str(ctx["cid"]), stage="Подготовлен корневой план"),
    )
    await announce(conn, dict(id=ctx["cid"], source_id=ctx["sid"]), status, stats)
    return dict(cycle=ctx["cid"], status=status, roots=stats["roots"], phrases=stats["remaining"])


async def return_leaves(conn, cycle, stats, *, pause=False):
    """Вызывается после освобождения активного слота в той же транзакции."""
    target = UUID(stats["fallback"])
    row = (
        (
            await conn.execute(
                text("""UPDATE vi_cycles SET status=:status,token=NULL,
       lease_until=NULL,next_try=clock_timestamp(),boundary=NULL,
       stats=stats||jsonb_build_object('root_trial',CAST(:trial AS text))
       WHERE id=:base AND source_id=:sid AND snapshot=:snap AND revision=:rev AND status='standby'
       RETURNING *"""),
                dict(
                    status="paused" if pause else "queued",
                    base=target,
                    sid=cycle["source_id"],
                    snap=cycle["snapshot"],
                    rev=cycle["revision"],
                    trial=str(cycle["id"]),
                ),
            )
        )
        .mappings()
        .one()
    )
    await announce(conn, row, row["status"], row["stats"])
    return dict(cycle=target, status=row["status"])


async def baseline(conn, ctx):
    # Фиксируем до первой публикации, иначе восстановленные и созданные строки
    # искусственно улучшат измеряемое покрытие.
    await conn.execute(
        text("""INSERT INTO vi_root_baseline
       SELECT :cid,o.source_item_key,o.id,o.is_available_in_source,
        coalesce(o.is_available_in_source AND o.vi_state->>'source'='products'
        AND o.vi_state->>'region'=:region AND o.vi_state->>'status' IN ('order','stock')
        AND o.vi_state->>'unconfirmed' IS DISTINCT FROM 'true'
        AND o.vi_state->>'checked_at' IS NOT NULL,false),
        (o.vi_state->>'checked_at')::timestamptz,
        v.sku IS NOT NULL
       FROM supplier_offers o LEFT JOIN vi_results v ON v.cycle_id=:base
        AND v.sku=o.source_item_key AND v.outcome IN ('created','attached','reactivated','rechecked')
       WHERE o.source_id=:sid AND o.vi_state IS NOT NULL"""),
        ctx,
    )
