# app/infrastructure/database/enrichment_inputs.py
"""Выборка подходящих карточек и технических полей одного конкретного предложения."""

from sqlalchemy import text

from app.domain.catalog_characteristics import raw_parameters
from app.domain.catalog_enrichment import input_hash
from app.domain.characteristics import dictionary, key

OTHER = """s.archived_at IS NULL AND NOT EXISTS
    (SELECT 1 FROM supplier_sources vi WHERE vi.supplier_id=o.supplier_id AND vi.adapter='vi_openapi')
    AND NOT EXISTS (SELECT 1 FROM supplier_sources src WHERE src.id=o.source_id
                    AND src.config->>'structured_only'='true')"""
ELIGIBLE = f"""p.archived_at IS NULL AND EXISTS
    (SELECT 1 FROM supplier_offers o JOIN suppliers s ON s.id=o.supplier_id WHERE o.product_id=p.id
     AND o.is_available_in_source AND {OTHER} AND (CAST(:supplier AS uuid) IS NULL OR o.supplier_id=CAST(:supplier AS uuid)))
    AND NOT (coalesce(p.attributes#>>'{{characteristic_provenance,authoritative}}','false')='true'
             AND CASE WHEN p.attributes->'characteristic_provenance' ? 'text_names'
                 THEN EXISTS (SELECT 1 FROM jsonb_array_elements(p.attributes->'characteristics') f
                   WHERE f->>'name' <> 'Единица измерения' AND NOT
                   ((p.attributes#>'{{characteristic_provenance,text_names}}') ? (f->>'name')))
                 ELSE p.attributes @? '$.characteristics[*] ? (@.name != "Единица измерения")' END)"""
UNPROCESSED = """NOT EXISTS (SELECT 1 FROM supplier_offers done WHERE done.product_id=p.id
    AND done.is_available_in_source AND done.characteristic_extraction IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM supplier_sources src WHERE src.id=done.source_id AND src.config->>'structured_only'='true')
    AND NOT (done.characteristic_extraction ? 'stale'))"""

CATEGORY = """CASE WHEN p.name ~* 'флан(ец|цы)' THEN 'фланцы'
    WHEN p.name ~* 'манометр|термометр|измерител|счетчик|счётчик' THEN 'приборы'
    WHEN p.name ~* 'кабел|провод ' THEN 'кабели'
    WHEN p.name ~* 'насос' THEN 'насосы'
    WHEN p.name ~* 'болт|шайб|гайка|винт|шпильк|анкер' THEN 'крепёж'
    WHEN p.name ~* 'труба|фитинг|отвод|муфта|переходник|тройник' THEN 'трубы и фитинги'
    WHEN p.name ~* 'кран|клапан|вентиль|задвижк' THEN 'арматура' ELSE 'прочие' END"""


async def next_products(conn, after, size, supplier, sample=False):
    order = (
        "row_number() OVER (PARTITION BY " + CATEGORY + " ORDER BY p.id),p.id" if sample else "p.id"
    )
    stmt = text(f"""SELECT p.id FROM products p WHERE {ELIGIBLE} AND {UNPROCESSED}
        AND (CAST(:after AS uuid) IS NULL OR p.id>CAST(:after AS uuid))
        ORDER BY {order} LIMIT :size""")
    return list(await conn.scalars(stmt, dict(after=after, size=size, supplier=supplier)))


# Приоритет у новых сведений из конкретного предложения. Наличие эталона
# на карточке не означает, что он исчерпывает техническое описание.
PENDING = """(obs.requested AND (o.characteristic_extraction IS NULL
             OR o.characteristic_extraction ? 'stale'))"""


async def inputs(conn, ids, supplier=None, *, offer_ids=None, selective_only=False):
    if not ids:
        return {}
    # В ответ не попадает original_payload целиком. Варианты разных SKU читаются раздельно.
    stmt = text(f"""SELECT DISTINCT ON (o.product_id,o_key) p.id product_id,p.name catalog_name,
        o.id offer_id,o.source_id,o.supplier_id,o.original_name name,o.supplier_article article,
        o.mpn_raw mpn,o.original_brand brand,o.original_manufacturer manufacturer,o.source_group_path category,
        obs.description,obs.params,o.characteristic_extraction previous,
        CASE WHEN CAST(:offer_ids AS uuid[]) IS NOT NULL THEN o.id END o_key
        FROM products p JOIN supplier_offers o ON o.product_id=p.id
        JOIN suppliers s ON s.id=o.supplier_id
        LEFT JOIN LATERAL (SELECT coalesce(i.original_payload->'_identity'->>'technical_characteristics',
            i.original_payload->>'technical_characteristics',i.original_payload->>'description') description,
            i.original_payload->'param' params, (i.original_payload->>'needs_enrichment'='true') IS TRUE requested
            FROM price_list_items i WHERE i.offer_id=o.id AND i.is_primary AND i.price_list_id IS NOT NULL
            ORDER BY i.id DESC LIMIT 1) obs ON true
        WHERE p.id=ANY(CAST(:ids AS uuid[])) AND p.archived_at IS NULL
        AND ({PENDING} OR (obs.requested AND CAST(:offer_ids AS uuid[]) IS NOT NULL)
             OR (NOT :selective_only AND {ELIGIBLE}))
        AND {OTHER} AND o.is_available_in_source
        AND (CAST(:offer_ids AS uuid[]) IS NULL OR o.id=ANY(CAST(:offer_ids AS uuid[])))
        AND (CAST(:supplier AS uuid) IS NULL OR o.supplier_id=CAST(:supplier AS uuid))
        ORDER BY o.product_id,o_key,{PENDING} DESC NULLS LAST,(o.characteristic_extraction IS NOT NULL) DESC,length(o.original_name) DESC,o.id""")
    result = {}
    for row in (
        await conn.execute(
            stmt,
            dict(ids=ids, supplier=supplier, offer_ids=offer_ids, selective_only=selective_only),
        )
    ).mappings():
        fields = {
            k: row[k]
            for k in (
                "name",
                "article",
                "mpn",
                "brand",
                "manufacturer",
                "category",
                "description",
                "catalog_name",
            )
        }
        d = dictionary()
        fields["structured"] = sorted(
            (n, v, u)
            for n, v, u in raw_parameters({"param": row["params"]})
            if key(n) in d.names
            and not any(w in key(n) for w in ("цен", "налич", "скидк", "остаток"))
        )
        # Имя объединённой карточки даёт контекст, доказательством служит текст конкретного SKU.
        signature = input_hash({k: v for k, v in fields.items() if k != "catalog_name"})
        entry = {
            k: row[k] for k in ("product_id", "offer_id", "source_id", "supplier_id", "previous")
        }
        result[row["offer_id"] if offer_ids is not None else row["product_id"]] = {
            **entry,
            "fields": fields,
            "hash": signature,
        }
    return result
