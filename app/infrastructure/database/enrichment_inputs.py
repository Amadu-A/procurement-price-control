# app/infrastructure/database/enrichment_inputs.py
"""Выборка подходящих карточек и технических полей одного конкретного предложения."""

from sqlalchemy import text

from app.domain.catalog_characteristics import raw_parameters
from app.domain.catalog_enrichment import input_hash
from app.domain.characteristics import dictionary
from app.infrastructure.database.active_offers import active_offer_sql

OFFER_TABLES = """supplier_offers o JOIN suppliers s ON s.id=o.supplier_id
    JOIN supplier_sources src ON src.id=o.source_id"""
ACTIVE_FOR_PRODUCT = f"SELECT 1 FROM {OFFER_TABLES} WHERE {active_offer_sql()}"
# Ограничение относится к предложению, а не к товару или всем structured_only.
# У КИПА запрет только для насосов kipa_xlsx. Профиль GRANDFAR независим.
# Для Ридан только фрагмент, оставшийся без структурных фактов.
VLM_ALLOWED = """(src.adapter NOT IN ('cnp','metallservis') AND
    (src.config->>'parser') IS DISTINCT FROM 'newinex_xlsx' AND
    (src.config->>'parser') IS DISTINCT FROM 'kipa_xlsx' AND
    (src.adapter <> 'ridan' OR o.source_details->>'ridan_residual' IS NOT NULL))"""
PENDING = f"""({VLM_ALLOWED} AND
    (o.characteristic_extraction IS NULL OR o.characteristic_extraction ? 'stale'))"""
ELIGIBLE = f"""p.archived_at IS NULL AND EXISTS
    ({ACTIVE_FOR_PRODUCT} AND {VLM_ALLOWED}
    AND (CAST(:supplier AS uuid) IS NULL OR o.supplier_id=CAST(:supplier AS uuid)))"""
UNPROCESSED = f"""EXISTS ({ACTIVE_FOR_PRODUCT} AND {PENDING}
    AND (CAST(:supplier AS uuid) IS NULL OR o.supplier_id=CAST(:supplier AS uuid)))"""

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


def technical_fields(row):
    raw = row.get("raw") or {}
    if row.get("ldrf"):
        # В экспорт ЛД попадают также тарифы и остатки. Из этого объекта нужны лишь свойства.
        raw = {"ldrf": True, "param": raw.get("param")}
    fields = {k: row[k] for k in ("name", "article", "mpn", "brand", "manufacturer", "category")}
    fields["catalog_name"] = fields["name"]
    if row.get("own_model"):
        fields["own_model"] = row["own_model"]
    fields["description"] = (
        None
        if row.get("ldrf")
        else (
            row.get("technical") or raw.get("technical_characteristics") or raw.get("description")
        )
    )
    fields["structured"] = sorted(
        [n, v, u]
        for data in ((raw,) if row.get("ldrf") else (raw, row.get("api") or {}))
        for n, v, u in raw_parameters(data)
        if n != "unit"
    )
    return fields


def build_item(row):
    fields = technical_fields(row)
    result = {
        k: row.get(k)
        for k in (
            "product_id",
            "offer_id",
            "source_id",
            "supplier_id",
            "version_id",
            "observation_id",
            "api_id",
        )
    }
    if row.get("own_model"):
        result["own_model"] = row["own_model"]
    if row.get("ldrf"):
        result["ldrf"] = True
    return dict(
        result,
        fields=fields,
        previous=row.get("ex"),
        hash=input_hash({k: v for k, v in fields.items() if k != "catalog_name"}),
    )


# Заголовок раздела, добавленный адаптером к витринному названию, не цитата.
PROJECTION = """o.product_id,o.id offer_id,o.source_id,o.supplier_id,o.current_version_id version_id,
    src.adapter='ldrf' AS ldrf,
    CASE WHEN src.adapter='ridan' THEN o.source_details->>'ridan_residual'
         WHEN src.adapter='adl' THEN coalesce(nullif(obs.own,''),o.original_name) ELSE coalesce(o.source_details->>'name',o.original_name) END name,
    CASE WHEN src.adapter='adl' THEN obs.own_model END own_model,
    o.supplier_article article,o.mpn_raw mpn,o.original_brand brand,o.original_manufacturer manufacturer,
    o.source_group_path category,o.characteristic_extraction ex,
    obs.observation_id,CASE WHEN o.source_details->>'profile'='valtec_public' THEN
        jsonb_build_object('param',o.source_details->'params')
        ELSE obs.raw END AS raw,coalesce(o.source_details#>>'{evidence,variant}',
        o.source_details->>'variant',obs.technical) AS technical,api.api_id,api.raw api"""

OBSERVATIONS = """
    LEFT JOIN LATERAL (
        SELECT i.id observation_id,i.original_payload->>'name' own,i.original_payload#>>'{_identity,model}' own_model,
            i.original_payload#>>'{_identity,technical_characteristics}' technical,
            CASE WHEN src.adapter='ldrf' THEN jsonb_build_object('param',i.original_payload->'param')
            ELSE (SELECT jsonb_object_agg(k,v) FROM jsonb_each(i.original_payload) f(k,v)
             WHERE k=ANY(CAST(:fields AS text[]))) END raw
        FROM price_list_items i WHERE i.offer_id=o.id AND i.source_id=o.source_id AND i.id>=o.identity_from_item
        AND i.is_primary AND i.price_list_id IS NOT NULL ORDER BY i.id DESC LIMIT 1) obs ON true
    LEFT JOIN LATERAL (
        SELECT i.id api_id,jsonb_build_object('technicalSpecifications',i.original_payload#>'{products,technicalSpecifications}',
            'weightAndDimensions',i.original_payload#>'{products,weightAndDimensions}') raw
        FROM price_list_items i WHERE i.offer_id=o.id AND i.source_id=o.source_id AND i.id>=o.identity_from_item
        AND i.is_primary AND i.original_payload ? 'products' ORDER BY i.observed_at DESC,i.id DESC LIMIT 1) api ON true
"""


def input_columns():
    return [
        "param",
        "technicalSpecifications",
        "weightAndDimensions",
        "description",
        "technical_characteristics",
        *dictionary().data["normalization"]["source_fields"],
    ]


async def inputs(
    conn, ids, supplier=None, *, offer_ids=None, selective_only=False, all_offers=False
):
    """План всегда по offer_id. В очереди карточки берём следующий ещё не обработанный SKU."""
    if not ids or offer_ids == []:
        return {}
    stmt = text(f"""SELECT {PROJECTION}
        FROM {OFFER_TABLES} JOIN products p ON o.product_id=p.id
        {OBSERVATIONS}
        WHERE o.product_id=ANY(CAST(:ids AS uuid[])) AND {active_offer_sql()} AND {VLM_ALLOWED}
        AND (NOT :selective_only OR {PENDING})
        AND (CAST(:offer_ids AS uuid[]) IS NULL OR o.id=ANY(CAST(:offer_ids AS uuid[])))
        AND (CAST(:supplier AS uuid) IS NULL OR o.supplier_id=CAST(:supplier AS uuid))
        ORDER BY o.product_id,{PENDING} DESC,o.id""")
    result = {}
    for row in (
        await conn.execute(
            stmt,
            dict(
                ids=list(ids),
                supplier=supplier,
                offer_ids=offer_ids,
                selective_only=selective_only,
                fields=input_columns(),
            ),
        )
    ).mappings():
        key = row["offer_id"] if offer_ids is not None or all_offers else row["product_id"]
        if key not in result:
            result[key] = build_item(row)
    return result
