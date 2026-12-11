# app/infrastructure/database/rashwork_offers.py
"""Сверка двух частичных серий одного поставщика внутри транзакции публикации."""

import re
from collections import Counter, defaultdict

from sqlalchemy import text

from app.domain.catalog import normalized

COMPARISON = "rashwork_comparison"
CATALOG = "rashwork_catalog"


def key(brand, mpn):
    return normalized(brand), normalized(mpn)


def compatible(left, right):
    """Требует одинаковые тип, DN, PN и непротиворечивые общие технические признаки."""

    def fields(params):
        result = defaultdict(set)
        for p in params:
            result[p["name"]].add((normalized(p["value"]), p.get("unit") or ""))
        return result

    a, b = fields(left), fields(right)
    required = {"Тип изделия", "Условный проход", "Номинальное давление"}
    return required <= a.keys() & b.keys() and all(
        len(a[k]) == len(b[k]) == 1 and a[k] == b[k] for k in a.keys() & b.keys()
    )


async def reconcile(conn, source, rows):
    profile = source["config"].get("parser")
    other = COMPARISON if profile == CATALOG else CATALOG
    entries = await conn.execute(
        text("""
        SELECT o.id, o.original_brand, o.mpn_raw, i.params
        FROM supplier_offers o JOIN supplier_sources s ON o.source_id=s.id
        JOIN LATERAL (SELECT original_payload->'param' AS params FROM price_list_items
            WHERE offer_id=o.id AND source_id=o.source_id AND price_list_id IS NOT NULL AND is_primary
            ORDER BY id DESC LIMIT 1) i ON true
        WHERE o.supplier_id=:supplier AND s.config->>'parser'=:other AND o.is_available_in_source
    """),
        {"supplier": source["supplier_id"], "other": other},
    )
    options = defaultdict(list)
    for entry in entries.mappings():
        options[key(entry["original_brand"], entry["mpn_raw"])].append(entry)
    counts = Counter(key(r["values"].get("brand"), r["values"].get("mpn")) for r in rows)
    current = (
        await conn.execute(
            text(
                "SELECT source_item_key,original_brand,mpn_raw FROM supplier_offers WHERE source_id=:source"
            ),
            {"source": source["id"]},
        )
    ).all()
    existing = {r.source_item_key for r in current}
    existing_models = {key(r.original_brand, r.mpn_raw) for r in current}
    history, promotions = {}, []
    for row in rows:
        k = key(row["values"].get("brand"), row["values"].get("mpn"))
        if (
            row["source_key"] in existing
            or k in existing_models
            or not all(k)
            or counts[k] != 1
            or len(options[k]) != 1
        ):
            continue
        entry = options[k][0]
        if not compatible(row["raw"]["param"], entry["params"] or []):
            continue
        if profile == COMPARISON:
            history[row["source_key"]] = entry["id"]
        else:
            promotions.append(dict(source=source["id"], code=row["source_key"], offer=entry["id"]))
    if promotions:
        await conn.execute(
            text("""UPDATE supplier_offers SET source_id=:source, source_item_key=:code
            WHERE id=:offer"""),
            promotions,
        )
    return history, len(promotions)


async def candidate_products(conn, source, incoming):
    """Читает целиком карточки кандидатов по кодам и упоминаниям для локальной поставки."""
    codes = sorted(
        {normalized(v.get(k)) for _, v, _ in incoming for k in ("article", "mpn")} - {""}
    )
    found = set()
    # Крупные регулярные выражения ограничиваем пакетами. Литеральные знаки артикула сохраняются.
    for start in range(0, len(codes), 128):
        batch = codes[start : start + 128]
        pattern = (
            r"(?:^|[^[:alnum:]_])(?:"
            + "|".join(re.escape(c) for c in batch)
            + r")(?:$|[^[:alnum:]_])"
        )
        rows = await conn.scalars(
            text("""
            SELECT id FROM products WHERE archived_at IS NULL AND normalized_mpn=ANY(CAST(:codes AS text[]))
            UNION SELECT product_id FROM supplier_offers
                WHERE supplier_id=:supplier OR lower(mpn_raw)=ANY(CAST(:codes AS text[]))
                  OR lower(supplier_article)=ANY(CAST(:codes AS text[]))
                  OR (original_name ~* :pattern AND
                      (original_brand IS NULL OR lower(original_brand)=ANY(CAST(:brands AS text[]))
                       OR original_name ~* :brand_pattern))
        """),
            {
                "codes": batch,
                "pattern": pattern,
                "supplier": source["supplier_id"],
                "brands": ["рашворк", "rushwork", "плеск", "plesk", "valtec"],
                "brand_pattern": "рашворк|rushwork|плеск|plesk|valtec",
            },
        )
        found.update(rows)
    return list(found)
