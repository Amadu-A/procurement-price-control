# app/infrastructure/database/characteristics.py
"""Пакетная нормализация сохранённых наблюдений. Не обращается к сети или моделям."""

import json
from collections import Counter, defaultdict
from datetime import UTC, datetime
from itertools import batched
from time import monotonic

from sqlalchemy import text

from app.domain.catalog_characteristics import compose, raw_parameters
from app.domain.characteristics import NUM, dictionary


def file_fields():
    return ["param", *dictionary().data["normalization"]["source_fields"]]


def projection(column):
    return f"(SELECT jsonb_object_agg(e.key,e.value) FROM jsonb_each({column}) e WHERE e.key=ANY(CAST(:fields AS text[])) AND e.value NOT IN ('null'::jsonb,'[]'::jsonb,'{{}}'::jsonb,'\"\"'::jsonb))"


_LOAD = """
    SELECT o.product_id, o.id AS offer_id, o.source_id, file.raw AS file, api.raw AS api,
           file.observation_id AS file_id, api.observation_id AS api_id
    FROM supplier_offers o JOIN suppliers s ON s.id=o.supplier_id AND s.archived_at IS NULL
    LEFT JOIN LATERAL (
        SELECT i.id AS observation_id, {file} AS raw FROM price_list_items i
        WHERE i.offer_id=o.id AND i.is_primary AND i.price_list_id IS NOT NULL
        ORDER BY i.id DESC LIMIT 1
    ) file ON true
    LEFT JOIN LATERAL (
        SELECT i.id AS observation_id, jsonb_strip_nulls(jsonb_build_object(
            'technicalSpecifications',i.original_payload->'products'->'technicalSpecifications',
            'weightAndDimensions',i.original_payload->'products'->'weightAndDimensions')) AS raw
        FROM price_list_items i WHERE i.offer_id=o.id AND i.is_primary AND i.original_payload ? 'products'
        ORDER BY i.observed_at DESC,i.id DESC LIMIT 1
    ) api ON true
    WHERE o.product_id=ANY(CAST(:ids AS uuid[])) AND o.is_available_in_source
    ORDER BY o.product_id,o.id
"""
_WRITE = text("""
    UPDATE products p SET attributes=p.attributes || x.patch
    FROM jsonb_to_recordset(CAST(:payload AS jsonb)) AS x(id uuid,patch jsonb) WHERE p.id=x.id
""")


async def read_sources(conn, args):
    groups = defaultdict(list)
    for row in (
        await conn.execute(text(_LOAD.format(file=projection("i.original_payload"))), args)
    ).mappings():
        for origin in ("file", "api"):
            if row[origin]:
                groups[row["product_id"]].append(
                    {
                        "source_id": row["source_id"],
                        "offer_id": row["offer_id"],
                        "observation_id": row[origin + "_id"],
                        "origin": origin,
                        "raw": row[origin],
                    }
                )
    return groups


async def inventory(engine, path):
    counts = defaultdict(Counter)
    after = None
    async with engine.connect() as conn:
        while True:
            where = "AND id>CAST(:after AS uuid)" if after else ""
            ids = (
                await conn.scalars(
                    text(
                        f"SELECT id FROM products WHERE archived_at IS NULL {where} ORDER BY id LIMIT 500"
                    ),
                    {"after": after},
                )
            ).all()
            if not ids:
                break
            groups = await read_sources(conn, {"ids": ids, "fields": file_fields()})
            for observations in groups.values():
                for item in observations:
                    for n, v, u in raw_parameters(item["raw"]):
                        count = counts[n, u]
                        count["n"] += 1
                        count["numbers"] += int(bool(NUM.fullmatch(v)))
            after = ids[-1]
            await conn.commit()
    staged = path.with_suffix(".part")
    with staged.open("w", encoding="utf8") as stream:
        for (n, u), count in sorted(counts.items()):
            print(json.dumps({"name": n, "unit": u, **count}, ensure_ascii=False), file=stream)
    staged.replace(path)
    return {"path": str(path), "pairs": len(counts)}


async def refresh_products(conn, ids):
    metrics = Counter()
    for batch in batched(ids, 500):
        args = {"ids": list(batch), "fields": file_fields()}
        previous = dict(
            (
                await conn.execute(
                    text("""
            SELECT id,attributes->'characteristic_provenance' FROM products
            WHERE id=ANY(CAST(:ids AS uuid[])) AND archived_at IS NULL"""),
                    args,
                )
            ).all()
        )
        groups = await read_sources(conn, args)
        updates = []
        for pid, metadata in previous.items():
            metrics["processed"] += 1
            patch = compose(groups[pid], metadata or {})
            if patch is not None:
                updates.append({"id": str(pid), "patch": patch})
                metadata = patch["characteristic_provenance"]
            if metadata["sources"]:
                metrics["with_characteristics"] += 1
            else:
                metrics["without_characteristics"] += 1
            metrics["conflicts"] += len(metadata["conflicts"])
            metrics["unresolved"] += sum(len(x["issues"]) for x in metadata["sources"])
        if updates:
            await conn.execute(_WRITE, {"payload": json.dumps(updates, ensure_ascii=False)})
            metrics["updated"] += len(updates)
    return metrics


async def refresh_file_changes(conn, price_id, previous_id):
    field = projection("i.original_payload")
    stmt = text(f"""
        WITH fresh AS (
            SELECT i.offer_id,{field} AS value FROM price_list_items i
            WHERE i.price_list_id=:current AND i.is_primary
        ), old AS (
            SELECT i.offer_id,{field} AS value FROM price_list_items i
            WHERE i.price_list_id=:previous AND i.is_primary
        )
        SELECT DISTINCT o.product_id FROM fresh FULL JOIN old USING(offer_id)
        JOIN supplier_offers o ON o.id=coalesce(fresh.offer_id,old.offer_id)
        WHERE fresh.value IS DISTINCT FROM old.value
           OR (fresh.offer_id IS NULL AND NOT o.is_available_in_source)
           OR (fresh.offer_id IS NOT NULL AND old.offer_id IS NULL)
    """)
    async with conn.stream_scalars(
        stmt, {"current": price_id, "previous": previous_id, "fields": file_fields()}
    ) as cursor:
        async for batch in cursor.partitions(500):
            await refresh_products(conn, batch)


async def backfill(engine, directory, batch_size):
    from app.infrastructure.database.product_identity import catalog_lock

    if not 1 <= batch_size <= 2000:
        raise ValueError("Размер пакета должен быть от 1 до 2000")
    version = dictionary().version
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"characteristics-v{version}.json"
    async with engine.connect() as conn:
        lock = "hashtextextended('procurement.characteristics',0)"
        if not await conn.scalar(text(f"SELECT pg_try_advisory_lock({lock})")):
            raise RuntimeError("Обработка характеристик уже выполняется")
        await conn.commit()
        try:
            state = (
                json.loads(path.read_text())
                if path.exists()
                else {
                    "dictionary_version": version,
                    "started_at": datetime.now(UTC).isoformat(),
                    "after": None,
                    "seconds": 0,
                    "counts": {},
                    "embedding_requests": 0,
                    "vlm_requests": 0,
                }
            )
            while not state.get("finished_at"):
                start = monotonic()
                async with conn.begin():
                    await catalog_lock(conn)
                    where = "AND id>CAST(:after AS uuid)" if state["after"] else ""
                    rows = (
                        await conn.scalars(
                            text(f"""SELECT id FROM products WHERE archived_at IS NULL {where}
                        ORDER BY id LIMIT :size"""),
                            {"after": state["after"], "size": batch_size},
                        )
                    ).all()
                    counts = await refresh_products(conn, rows)
                if rows:
                    state["after"] = str(rows[-1])
                    state["counts"] = dict(Counter(state["counts"]) + counts)
                else:
                    state["finished_at"] = datetime.now(UTC).isoformat()
                state["seconds"] += monotonic() - start
                staged = path.with_suffix(".part")
                staged.write_text(json.dumps(state), encoding="utf8")
                staged.replace(path)
            return state
        finally:
            await conn.execute(text(f"SELECT pg_advisory_unlock({lock})"))
            await conn.commit()
