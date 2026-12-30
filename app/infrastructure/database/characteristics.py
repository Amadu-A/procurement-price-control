# app/infrastructure/database/characteristics.py
"""Пакетная нормализация сохранённых наблюдений. Не обращается к сети или моделям."""

import json
from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from itertools import batched
from time import monotonic

from sqlalchemy import text

from app.domain.catalog_characteristics import compose, raw_parameters
from app.domain.catalog_enrichment import merge_text_sources, tag, unclassified
from app.domain.characteristics import NUM, dictionary
from app.domain.dreno import supplement
from app.domain.terms import area_for
from app.domain.valve_requirements import SUPPLEMENT_VERSION
from app.domain.xlsx_profile import EQUIPMENT_PROFILES, KFLEX_PROFILE, KPSR_PROFILE
from app.infrastructure.database.active_offers import active_offer_sql
from app.infrastructure.database.enrichment_inputs import ACTIVE_FOR_PRODUCT, OFFER_TABLES
from app.infrastructure.database.rashwork_offers import CATALOG
from app.infrastructure.database.term_observations import record

_skip_retag = ContextVar("skip_retag", default=False)
_SUPPLEMENT_PROFILES = [
    CATALOG,
    KPSR_PROFILE,
    KFLEX_PROFILE,
    *EQUIPMENT_PROFILES,
    "ldrf",
    "kipa_xlsx",
]


@contextmanager
def skip_retag():
    """Адресная правка сводных полей не меняет извлечение других продавцов на общей карточке."""
    token = _skip_retag.set(True)
    try:
        yield
    finally:
        _skip_retag.reset(token)


def file_fields():
    return ["param", *dictionary().data["normalization"]["source_fields"]]


def projection(column):
    # Обе серии CNP передают проверенные ячейки. Для сравнения редакций и
    # первичного чтения нужен один состав полей, без цен и пределов серии.
    return f"""CASE WHEN src.config->>'parser'='kipa_xlsx' THEN
        jsonb_build_object('kipa',true,'param',{column}->'param','unit',{column}->'unit',
          'variant_source',jsonb_strip_nulls(jsonb_build_object(
            'code',{column}->'kipa_part',
            'sheet',{column}->'sheet',
            'row',{column}->'row',
            'cell',{column}->'price_cell',
            'param_sources',{column}->'param_sources')))
        WHEN src.adapter IN ('cnp','ridan','metallservis')
                         OR src.config->>'parser'='newinex_xlsx' THEN
        jsonb_build_object(CASE WHEN src.config->>'parser'='newinex_xlsx' THEN 'newinex'
                               ELSE src.adapter END,true,'param',{column}->'param','unit',{column}->'unit',
          'variant_source',jsonb_strip_nulls(jsonb_build_object(
            'sheet',{column}->'source_terms'->'sheet',
            'row',coalesce({column}->'source_terms'->'row',{column}->'quote'->'row'),
            'cell',{column}->'source_terms'->'cell',
            'page',{column}->'source_terms'->'page',
            'param_sources',{column}->'param_sources')))
        ELSE (SELECT jsonb_object_agg(e.key,CASE WHEN e.key='columns' THEN
                jsonb_build_object('A',e.value->'A','B',e.value->'B','D',e.value->'D','E',e.value->'E')
                ELSE e.value END) FROM jsonb_each({column}) e
        WHERE (e.key=ANY(CAST(:fields AS text[]))
               OR (src.config->>'parser'='electropompa' AND {column}->>'brand'='DRENO'
                   AND {column}->>'model'='B4' AND e.key IN
                    ('brand','article','name','series','model','mpn','columns','row','sheet'))
               OR (e.key='unit' AND src.config->>'parser'=ANY(CAST(:supplement_profiles AS text[]))))
          AND e.value NOT IN ('null'::jsonb,'[]'::jsonb,'{{}}'::jsonb,'\"\"'::jsonb)) END"""


_LOAD = """
    SELECT o.product_id, o.id AS offer_id, o.source_id, o.supplier_id, o.sku,
           coalesce(snap.adl_name,o.source_details->>'name', o.original_name) AS title,
           EXISTS (SELECT 1 FROM supplier_sources vi WHERE vi.supplier_id=o.supplier_id
                   AND vi.adapter='vi_openapi') AS reference,
           snap.origin, snap.observation_id, snap.observed_at, snap.raw, snap.supplement
    FROM {tables} JOIN products p ON p.id=o.product_id
    CROSS JOIN LATERAL (
        SELECT DISTINCT ON (h.origin,h.raw,h.supplement) h.* FROM (
        SELECT 'file' AS origin, i.id AS observation_id, i.observed_at,
               CASE WHEN src.adapter='adl' THEN i.original_payload->>'name' END AS adl_name,
               CASE WHEN o.source_details->>'profile'='valtec_public' THEN
                 jsonb_build_object('valtec',true,'param',o.source_details->'params',
                    'variant_source',coalesce(o.source_details->'evidence',
                      jsonb_build_object('edition',o.source_details->'edition','sheet',o.source_details->'sheet',
                      'variant_cell',o.source_details->'variant_cell','variant',o.source_details->'variant')))
               WHEN src.adapter='ldrf' THEN
                 jsonb_build_object('ldrf',true,'param',i.original_payload->'param','unit',i.original_payload->'unit',
                    'ldrf_first_dn',CASE WHEN i.original_payload->'_identity'->>'_ldrf_dn2' IS NOT NULL
                      THEN i.original_payload->'_identity'->>'_ldrf_dn' END)
               WHEN src.adapter IN ('fiztech','adl') THEN
                 jsonb_build_object(src.adapter,true,'param',i.original_payload->'param','unit',i.original_payload->'unit')
               ELSE {file} END AS raw,
               (src.adapter IN ('cnp','ridan','metallservis') OR src.config->>'parser'=ANY(CAST(:supplement_profiles AS text[]))) IS TRUE AS supplement
         FROM (SELECT l.* FROM price_list_items l
            WHERE l.offer_id=o.id AND l.source_id=o.source_id AND l.id>=o.identity_from_item
            AND l.is_primary AND l.price_list_id IS NOT NULL ORDER BY l.id DESC LIMIT 1) i
        UNION ALL
        SELECT 'api', i.id, i.observed_at, NULL::text, jsonb_strip_nulls(jsonb_build_object(
            'technicalSpecifications',i.original_payload->'products'->'technicalSpecifications',
            'weightAndDimensions',i.original_payload->'products'->'weightAndDimensions',
            'unit',i.original_payload->'products'->'unit')), false
        FROM price_list_items i WHERE i.offer_id=o.id AND i.source_id=o.source_id
            AND i.id>=o.identity_from_item AND i.is_primary AND i.original_payload ? 'products'
        ) h WHERE h.raw IS NOT NULL AND h.raw <> '{{}}'::jsonb
        ORDER BY h.origin,h.raw,h.supplement,h.observed_at DESC,h.observation_id DESC
    ) snap
    WHERE o.product_id=ANY(CAST(:ids AS uuid[])) AND {active}
"""
_WRITE = text("""
    UPDATE products p SET attributes=p.attributes || x.patch
    FROM jsonb_to_recordset(CAST(:payload AS jsonb)) AS x(id uuid,patch jsonb) WHERE p.id=x.id
""")


async def read_sources(conn, args):
    groups = defaultdict(list)
    for row in (
        await conn.execute(
            text(
                _LOAD.format(
                    file=projection("i.original_payload"),
                    tables=OFFER_TABLES,
                    active=active_offer_sql(),
                )
            ),
            {
                **args,
                "supplement_profiles": _SUPPLEMENT_PROFILES,
            },
        )
    ).mappings():
        if row["raw"]:
            entry = dict(row)
            if row["origin"] == "file" and "columns" in row["raw"]:
                entry["raw"] = supplement(row["raw"])
            groups[row["product_id"]].append(entry)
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
                        f"""SELECT id FROM products p WHERE p.archived_at IS NULL {where}
                        AND EXISTS ({ACTIVE_FOR_PRODUCT}) ORDER BY id LIMIT 500"""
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
        previous = (
            await conn.execute(
                text("""
            SELECT id,attributes->'characteristic_provenance' AS meta,attributes ? 'characteristic_text',
                attributes->'characteristics' AS old_facts FROM products
            WHERE id=ANY(CAST(:ids AS uuid[])) AND archived_at IS NULL"""),
                args,
            )
        ).all()
        extracted = defaultdict(list)
        retagged = []
        events = []
        for pid, title, source in await conn.execute(
            text(f"""
            SELECT o.product_id,o.original_name,o.characteristic_extraction
            FROM {OFFER_TABLES} JOIN products p ON p.id=o.product_id
            WHERE o.product_id=ANY(CAST(:ids AS uuid[])) AND {active_offer_sql()}
              AND o.characteristic_extraction IS NOT NULL
              AND NOT (o.characteristic_extraction ? 'stale') ORDER BY o.id"""),
            args,
        ):
            raw = source.pop("input", {}) or {}
            issues = source.pop("issues", []) or []
            source.pop("model_cache", None)
            if source.get("schema_version") or source.get("zenon_version"):
                source["category"] = raw.get("category")
            if not _skip_retag.get() and source.get("dictionary_revision") != dictionary().revision:
                area = area_for(raw.get("name") or title)
                existing = source["facts"]
                if not source.get("dictionary_revision") and issues and raw.get("name"):
                    existing += unclassified(dict(raw, note=raw.get("description", "")), issues)
                source.update(
                    facts=[tag(f, area) for f in existing],
                    dictionary_revision=dictionary().revision,
                )
                retagged.append(
                    dict(
                        id=source["offer_id"],
                        patch=dict(
                            facts=source["facts"], dictionary_revision=dictionary().revision
                        ),
                    )
                )
            extracted[pid].append(source)
        if retagged:
            await conn.execute(
                text("""UPDATE supplier_offers o SET characteristic_extraction=o.characteristic_extraction||r.patch
                FROM jsonb_to_recordset(CAST(:data AS jsonb)) r(id uuid,patch jsonb) WHERE o.id=r.id"""),
                {"data": json.dumps(retagged)},
            )
        groups = await read_sources(conn, args)
        updates = []
        for pid, metadata, old_text, old_facts in previous:
            metrics["processed"] += 1
            metadata = metadata or {}
            if extracted[pid] or metadata.get("text_sources"):
                patch = compose(groups[pid], {})
                facts, meta = merge_text_sources(
                    patch["characteristics"], patch["characteristic_provenance"], extracted[pid]
                )
                patch = (
                    {"characteristics": facts, "characteristic_provenance": meta}
                    if meta != metadata or facts != old_facts
                    else None
                )
            else:
                patch = compose(groups[pid], metadata)
            if patch is not None:
                old = {(f["name"], f["value"], f.get("unit")) for f in (old_facts or ())}
                new = {(f["name"], f["value"], f.get("unit")) for f in patch["characteristics"]}
                metrics["added"] += len(new - old)
                metrics["removed"] += len(old - new)
                metrics["bindings"] += sum(
                    len(s["bindings"]) for s in patch["characteristic_provenance"]["sources"]
                )
                updates.append({"id": str(pid), "patch": patch})
                metadata = patch["characteristic_provenance"]
                terms = []
                for src in metadata["sources"]:
                    for original, _, variant, target in src["bindings"]:
                        if variant:
                            terms.extend((original, target))
                    for f in src["issues"]:
                        terms.append(f["evidence"])
                        events.append(
                            (
                                src["signature"][2],
                                str(src.get("observation_id") or src["signature"][0]),
                                f,
                            )
                        )
                for src in extracted[pid]:
                    if src.get("schema_version") or src.get("zenon_version"):
                        # Заголовок общей карточки может принадлежать другому продавцу.
                        for fact in src["facts"]:
                            terms.append(
                                " ".join(
                                    filter(None, (fact["name"], fact["value"], fact.get("unit")))
                                )
                            )
                            if fact.get("evidence"):
                                terms.append(fact["evidence"])
                        if src.get("category"):
                            terms.append(src["category"])
                    for f in src["facts"]:
                        if f.get("usage") == ["search"] or f.get("alias_id"):
                            terms.append(
                                " ".join(
                                    filter(
                                        None,
                                        [f["original_name"], f["name"], f["value"], f.get("unit")],
                                    )
                                )
                            )
                            events.append(("enrichment", src["offer_id"], f))
                if terms:
                    metrics["text_cards"] += 1
                if terms or old_text:
                    patch["characteristic_text"] = " ".join(dict.fromkeys(terms))[:3500]
                if not metadata["sources"] and not extracted[pid]:
                    metrics["missing_source"] += 1
            if metadata["sources"] or any(src["facts"] for src in metadata.get("text_sources", ())):
                metrics["with_characteristics"] += 1
            else:
                metrics["without_characteristics"] += 1
            metrics["conflicts"] += len(metadata["conflicts"])
            metrics["unresolved"] += sum(len(x["issues"]) for x in metadata["sources"])
        if updates:
            await record(conn, events)
            await conn.execute(_WRITE, {"payload": json.dumps(updates, ensure_ascii=False)})
            metrics["updated"] += len(updates)
    return metrics


async def refresh_file_changes(conn, price_id, previous_id):
    field = projection("i.original_payload")
    stmt = text(f"""
        WITH fresh AS (
            SELECT i.offer_id,{field} AS value,i.original_payload->'_available' AS availability FROM price_list_items i
            LEFT JOIN supplier_sources src ON src.id=i.source_id
            WHERE i.price_list_id=:current AND i.is_primary
        ), old AS (
            SELECT i.offer_id,{field} AS value,i.original_payload->'_available' AS availability FROM price_list_items i
            LEFT JOIN supplier_sources src ON src.id=i.source_id
            WHERE i.price_list_id=:previous AND i.is_primary
        )
        SELECT DISTINCT o.product_id FROM fresh FULL JOIN old USING(offer_id)
        JOIN supplier_offers o ON o.id=coalesce(fresh.offer_id,old.offer_id)
        WHERE fresh.value IS DISTINCT FROM old.value
           OR fresh.availability IS DISTINCT FROM old.availability
           OR (fresh.offer_id IS NULL AND NOT o.is_available_in_source)
           OR (fresh.offer_id IS NOT NULL AND old.offer_id IS NULL)
    """)
    async with conn.stream_scalars(
        stmt,
        {
            "current": price_id,
            "previous": previous_id,
            "fields": file_fields(),
            "supplement_profiles": _SUPPLEMENT_PROFILES,
        },
    ) as cursor:
        async for batch in cursor.partitions(500):
            await refresh_products(conn, batch)


async def refresh_missing_supplements(conn, price_id, profile=CATALOG):
    """Восстанавливает только устаревшие карточки принятого выпуска без перепубликации цен."""
    statement = text(f"""
        SELECT DISTINCT p.id
        FROM price_lists f
        JOIN supplier_sources src ON src.id=f.source_id
        JOIN price_list_items i ON i.price_list_id=f.id AND i.is_primary
        JOIN supplier_offers o ON o.id=i.offer_id AND o.source_id=f.source_id
        JOIN products p ON p.id=o.product_id
        JOIN suppliers s ON s.id=o.supplier_id
        WHERE f.id=:price AND f.is_current AND src.config->>'parser'=:profile
          AND {active_offer_sql()} AND o.current_version_id=i.offer_version_id
          AND (:profile <> 'kflex_xlsx' OR NOT (
                   coalesce(p.attributes->'characteristics','[]'::jsonb) @> (i.original_payload->'param')
              ))
          AND NOT EXISTS (
              SELECT 1 FROM jsonb_array_elements(
                  p.attributes#>'{{characteristic_provenance,sources}}'
              ) AS source
              WHERE source->'signature'->>0=o.id::text AND source->>'supplement'=:version
          )
        ORDER BY p.id
    """)
    updated = 0
    if profile not in {CATALOG, KFLEX_PROFILE}:
        raise ValueError("Профиль не поддерживает восстановление характеристик")
    params = {"price": price_id, "profile": profile, "version": SUPPLEMENT_VERSION}
    async with conn.stream_scalars(statement, params) as cursor:
        async for batch in cursor.partitions(500):
            updated += (await refresh_products(conn, batch))["updated"]
    return updated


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
                            text(f"""SELECT id FROM products p WHERE p.archived_at IS NULL {where}
                        AND EXISTS ({ACTIVE_FOR_PRODUCT}) ORDER BY id LIMIT :size"""),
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
