# app/infrastructure/database/enrichment_inputs.py
"""Выборка подходящих карточек и технических полей одного конкретного предложения."""

from sqlalchemy import text

from app.domain.catalog_characteristics import raw_parameters
from app.domain.catalog_enrichment import input_hash
from app.domain.characteristics import key
from app.domain.zenon_facts import PROFILE_VERSION
from app.infrastructure.database.active_offers import active_offer_sql

OFFER_TABLES = """supplier_offers o JOIN suppliers s ON s.id=o.supplier_id
    JOIN supplier_sources src ON src.id=o.source_id"""
ACTIVE_FOR_PRODUCT = f"SELECT 1 FROM {OFFER_TABLES} WHERE {active_offer_sql()}"
# Для эталонной номенклатуры по-прежнему достаточно структурированных полей без VLM.
OTHER = """NOT EXISTS
    (SELECT 1 FROM supplier_sources vi WHERE vi.supplier_id=o.supplier_id AND vi.adapter='vi_openapi')
    AND src.config->>'structured_only' IS DISTINCT FROM 'true'"""
ELIGIBLE = f"""p.archived_at IS NULL AND EXISTS
    ({ACTIVE_FOR_PRODUCT} AND {OTHER} AND (CAST(:supplier AS uuid) IS NULL OR o.supplier_id=CAST(:supplier AS uuid)))
    AND NOT (coalesce(p.attributes#>>'{{characteristic_provenance,authoritative}}','false')='true'
             AND EXISTS ({ACTIVE_FOR_PRODUCT}
                 AND o.supplier_id::text=p.attributes#>>'{{characteristic_provenance,reference_group,0}}'
                 AND coalesce(nullif(o.sku,''),o.id::text)=p.attributes#>>'{{characteristic_provenance,reference_group,1}}')
             AND CASE WHEN p.attributes->'characteristic_provenance' ? 'text_names'
                 THEN EXISTS (SELECT 1 FROM jsonb_array_elements(p.attributes->'characteristics') f
                   WHERE f->>'name' <> 'Единица измерения' AND NOT
                   ((p.attributes#>'{{characteristic_provenance,text_names}}') ? (f->>'name')))
                 ELSE p.attributes @? '$.characteristics[*] ? (@.name != "Единица измерения")' END)"""
UNPROCESSED = f"""NOT EXISTS ({ACTIVE_FOR_PRODUCT}
    AND o.characteristic_extraction IS NOT NULL AND src.config->>'structured_only' IS DISTINCT FROM 'true'
    AND NOT (o.characteristic_extraction ? 'stale'))"""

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
SANTECH = "((src.adapter='santech' AND s.slug='santech') IS TRUE)"
ZENON = "((src.config->>'parser'='zenon_xlsx') IS TRUE)"
SPECIFIC = f"({SANTECH} OR {ZENON})"
PENDING = f"""((obs.requested OR {SPECIFIC}) AND (o.characteristic_extraction IS NULL
             OR o.characteristic_extraction ? 'stale'))"""


async def inputs(conn, ids, supplier=None, *, offer_ids=None, selective_only=False):
    if not ids:
        return {}
    # В ответ не попадает original_payload целиком. Варианты разных SKU читаются раздельно.
    stmt = text(f"""SELECT DISTINCT ON (o.product_id,o_key) p.id product_id,CASE WHEN {SPECIFIC} THEN o.original_name ELSE p.name END catalog_name,
        {SANTECH} AS santech, {ZENON} AS zenon, o.current_version_id AS version_id,obs.observation_id,
        o.id offer_id,o.source_id,o.supplier_id,o.original_name name,o.supplier_article article,
        o.mpn_raw mpn,o.original_brand brand,o.original_manufacturer manufacturer,o.source_group_path category,
        obs.description,obs.params,o.characteristic_extraction previous,
        CASE WHEN CAST(:offer_ids AS uuid[]) IS NOT NULL THEN o.id END o_key
        FROM {OFFER_TABLES} JOIN products p ON o.product_id=p.id
        LEFT JOIN LATERAL (SELECT i.id observation_id,coalesce(i.original_payload->'_identity'->>'technical_characteristics',
            i.original_payload->>'technical_characteristics',i.original_payload->>'description') description,
            i.original_payload->'param' params, (i.original_payload->>'needs_enrichment'='true') IS TRUE requested
            FROM price_list_items i WHERE i.offer_id=o.id AND i.source_id=o.source_id
            AND (NOT {SPECIFIC} OR i.id>=o.identity_from_item)
            AND i.is_primary AND i.price_list_id IS NOT NULL
            ORDER BY i.id DESC LIMIT 1) obs ON true
        WHERE p.id=ANY(CAST(:ids AS uuid[])) AND {active_offer_sql()}
        AND ({PENDING} OR ((obs.requested OR {SPECIFIC}) AND CAST(:offer_ids AS uuid[]) IS NOT NULL)
             OR (NOT :selective_only AND {ELIGIBLE}))
        AND {OTHER}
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
        fields["structured"] = sorted(
            (n, v, u)
            for n, v, u in raw_parameters({"param": row["params"]})
            if not any(w in key(n) for w in ("цен", "налич", "скидк", "остаток"))
        )
        # Имя объединённой карточки даёт контекст, доказательством служит текст конкретного SKU.
        technical = {k: v for k, v in fields.items() if k != "catalog_name"}
        if row["zenon"]:
            technical["zenon_version"] = PROFILE_VERSION
        signature = input_hash(technical)
        entry = {
            k: row[k] for k in ("product_id", "offer_id", "source_id", "supplier_id", "previous")
        }
        result[row["offer_id"] if offer_ids is not None else row["product_id"]] = {
            **entry,
            "santech": row["santech"],
            "zenon": row["zenon"],
            "version_id": row["version_id"],
            "observation_id": row["observation_id"],
            "fields": fields,
            "hash": signature,
        }
    return result
