# app/infrastructure/database/term_refresh.py
"""Пересмотр только сохранённых исходников, без повторного вызова извлечения и смены цен."""

import hashlib
from collections import Counter
from uuid import uuid4

from sqlalchemy import text

from app.domain.characteristics import dictionary, key
from app.infrastructure.database.active_offers import active_offer_sql
from app.infrastructure.database.characteristics import refresh_products
from app.infrastructure.database.enrichment_inputs import ACTIVE_FOR_PRODUCT
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.term_registry import dump


async def cohort(conn):
    # После публикации меняются и физический порядок строк, и сами критерии отбора.
    pinned = await conn.scalar(
        text("""SELECT selector->'ids' FROM characteristic_refresh
        WHERE selector ? 'ids' ORDER BY created_at LIMIT 1""")
    )
    if pinned:
        return pinned
    ids = list(
        await conn.scalars(
            text(f"""SELECT DISTINCT z.product_id FROM supplier_sources src
      JOIN suppliers s ON s.id=src.supplier_id CROSS JOIN LATERAL
      (SELECT o.product_id FROM supplier_offers o JOIN products p ON p.id=o.product_id
       WHERE o.source_id=src.id AND {active_offer_sql()} LIMIT 14) z""")
        )
    )
    for clause in (
        "p.attributes#>'{characteristic_provenance,text_sources}' IS NOT NULL",
        "jsonb_path_exists(p.attributes,'$.characteristic_provenance.sources[*].issues[0]')",
        "jsonb_array_length(p.attributes#>'{characteristic_provenance,sources}')>=2",
        "true",
    ):
        if len(set(ids)) < 880:
            ids.extend(
                await conn.scalars(
                    text(
                        f"SELECT p.id FROM products p WHERE p.archived_at IS NULL AND EXISTS ({ACTIVE_FOR_PRODUCT}) AND "
                        + clause
                        + " ORDER BY p.id LIMIT 140"
                    )
                )
            )
    return sorted(map(str, dict.fromkeys(ids)))[:997]


def affected(meta, names, common=()):
    if any(key(f["name"]) in names for f in common):
        return True
    for src in meta.get("sources", ()):
        if any(
            key(f["name"]) in names for f in (*src.get("issues", ()), *src.get("additional", ()))
        ):
            return True
        if any(
            key(label) in names or key(target) in names
            for label, _, _, target in src.get("bindings", ())
        ):
            return True
    return any(
        key(f.get("original_name") or f["name"]) in names or key(f["name"]) in names
        for src in meta.get("text_sources", ())
        for f in src["facts"]
    )


async def select_batch(conn, selector, after):
    size = selector.get("batch", 100)
    args = dict(
        after=after,
        size=size,
        source=selector.get("source"),
        lo=selector.get("lo"),
        hi=selector.get("hi"),
        ids=selector.get("ids"),
    )
    parts = ["p.archived_at IS NULL"]
    if after:
        parts.append("p.id>:after")
    if args["lo"]:
        parts.append("p.id>=:lo")
    if args["hi"]:
        parts.append("p.id<=:hi")
    source_filter = " AND o.source_id=:source" if args["source"] else ""
    parts.append(f"EXISTS ({ACTIVE_FOR_PRODUCT}{source_filter})")
    if args["ids"] is not None:
        parts.append("p.id=ANY(CAST(:ids AS uuid[]))")
    fields = (
        "p.attributes->'characteristic_provenance',p.attributes->'characteristics'"
        if selector.get("names")
        else "NULL,NULL"
    )
    sql = (
        "SELECT p.id,"
        + fields
        + " FROM products p WHERE "
        + " AND ".join(parts)
        + " ORDER BY p.id LIMIT :size"
    )
    rows = (await conn.execute(text(sql), args)).all()
    names = set(selector.get("names", []))
    return rows, [
        pid for pid, meta, common in rows if not names or affected(meta or {}, names, common or ())
    ]


async def schedule(engine, selector, apply=False):
    if not 1 <= selector.get("batch", 100) <= 500:
        raise ValueError("Размер пакета от 1 до 500")
    selector = {k: v for k, v in selector.items() if v}
    if not selector.keys() - {"batch"}:
        raise ValueError("Нужен ограниченный отбор и пакет от 1 до 500")
    async with engine.begin() as conn:
        if selector.pop("sample", False):
            selector["ids"] = await cohort(conn)
        report = dict(revision=dictionary().revision, preview=not apply)
        if "ids" in selector:
            report.update(
                cohort_hash=hashlib.sha256(str(selector["ids"]).encode()).hexdigest(),
                size=len(selector["ids"]),
            )
        if not apply:
            metrics = Counter()
            page = None
            while True:
                rows, ids = await select_batch(conn, selector, page)
                if not rows:
                    break
                metrics["scanned"] += len(rows)
                async with conn.begin_nested() as part:
                    metrics.update(await refresh_products(conn, ids))
                    await part.rollback()
                page = rows[-1][0]
                if not selector.get("ids") and metrics["scanned"] >= 2000:
                    report["limited"] = True
                    break
            return dict(report, stats=metrics)
        ident = uuid4()
        await conn.execute(
            text("""INSERT INTO characteristic_refresh(id,revision,selector)
              VALUES (:id,:rev,CAST(:selector AS jsonb)) ON CONFLICT DO NOTHING"""),
            dict(id=ident, rev=dictionary().revision, selector=dump(selector)),
        )
        return dict(
            report,
            job=await conn.scalar(
                text("""SELECT id FROM characteristic_refresh
            WHERE selector=CAST(:data AS jsonb) ORDER BY created_at DESC LIMIT 1"""),
                dict(data=dump(selector)),
            ),
        )


async def advance(engine):
    async with engine.begin() as conn:
        job = (
            (
                await conn.execute(
                    text("""SELECT * FROM characteristic_refresh
         WHERE state IN ('queued','running') AND revision<=:rev ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED"""),
                    dict(rev=dictionary().revision),
                )
            )
            .mappings()
            .one_or_none()
        )
        if not job:
            return False
        try:
            async with conn.begin_nested():
                rows, ids = await select_batch(conn, job["selector"], job["cursor_id"])
                stats = Counter(job["stats"])
                stats["scanned"] += len(rows)
                if ids:
                    await catalog_lock(conn)
                    stats.update(await refresh_products(conn, ids))
                await conn.execute(
                    text("""UPDATE characteristic_refresh SET cursor_id=:cursor,stats=CAST(:stats AS jsonb),
                    state=:status,updated_at=now() WHERE id=:id"""),
                    dict(
                        cursor=rows[-1][0] if rows else job["cursor_id"],
                        stats=dump(stats),
                        status="running" if rows else "completed",
                        id=job["id"],
                    ),
                )
        except Exception as exc:
            await conn.execute(
                text("""UPDATE characteristic_refresh SET state='failed',error=:reason,
                updated_at=now() WHERE id=:id"""),
                dict(id=job["id"], reason=type(exc).__name__),
            )
        return True


async def resume(engine, job):
    async with engine.begin() as conn:
        ident = await conn.scalar(
            text("""UPDATE characteristic_refresh SET state='queued',error=NULL,
            updated_at=now() WHERE id=:id AND state='failed' RETURNING id"""),
            dict(id=job),
        )
        if not ident:
            raise ValueError("Нет остановленного задания с таким ID")
        return {"job": ident, "state": "queued"}
