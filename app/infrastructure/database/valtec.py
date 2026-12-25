# app/infrastructure/database/valtec.py
"""Смена выпуска публичного каталога. Пары проверяются в пределах одного источника."""

from collections import defaultdict

from sqlalchemy import select, text, update

from app.domain import valtec
from app.infrastructure.database.schema import offers, price_lists, products

CONDITIONS = """jsonb_build_array(v.currency,v.vat_mode,v.vat_rate,v.price_unit,v.price_quantity,
v.pack_quantity,v.minimum_order_quantity,v.order_increment,v.contract_guid,v.organization_guid,
v.project_code,v.discount_included,v.payment_terms,v.delivery_terms,v.source_type,v.source_terms,
v.wholesale_price IS NOT NULL,v.retail_price IS NOT NULL,v.listed_price IS NOT NULL)"""


def pairs(rows, links, current):
    groups = defaultdict(list)
    for row in rows:
        meta = links[row["key"]]["source_details"]
        if meta["article"]:
            groups[meta["article"].strip().casefold()].append((row, meta))
    result = {}
    for group in groups.values():
        actual = [p for p in group if p[0]["file"] == current]
        previous = [p for p in group if p[0]["file"] != current]
        if len(actual) != 1 or len(previous) != 1:
            continue
        (a, new), (b, old) = actual[0], previous[0]
        if (
            a["product_id"] != b["product_id"]
            or a["conditions"] != b["conditions"]
            or new["edition"] <= old["edition"]
            or any(new[k] != old[k] for k in ("sheet", "group", "name", "article", "header"))
            or bool(new["variant"]) == bool(old["variant"])
            or (new["variant"] or old["variant"]).strip() in {"0", "-", "—"}
        ):
            continue
        if not new["variant"]:
            valtec.display(links[a["key"]], old)
        elif not old["variant"]:
            # После возврата полной колонки ссылка на прошлый выпуск больше не нужна
            # у закрытой пустой строки. Само наблюдение остаётся в истории.
            old.pop("evidence", None)
            valtec.display(links[b["key"]])
        old["successor"] = a["key"]
        result[b["key"]] = a["key"]
    return result


async def edition(conn, source, parsed, price_id):
    """При ручной поставке, срезе или другой книге условия публичной серии не применяем."""
    if parsed.parser_version != valtec.VERSION:
        return None
    file = (
        (await conn.execute(select(price_lists).where(price_lists.c.id == price_id)))
        .mappings()
        .one()
    )
    day = valtec.publication(file)
    if (
        not day
        or not valtec.website(source.get("url"))
        or source["config"].get("sheets")
        or source["config"].get("sheet")
    ):
        for row in parsed.rows:
            if info := row.pop("source_details", None):
                row["values"]["name"] = info["name"]
        return None
    for row in parsed.rows:
        row["source_details"]["edition"] = day.isoformat()
    return day


async def successors(conn, sid, price_id, previous_id):
    """Отсутствие в выпуске само по себе не выключает строку частичного источника."""
    if not previous_id:
        return set()
    rows = [
        dict(r)
        for r in (
            await conn.execute(
                text(f"""
    SELECT o.id,o.product_id,o.original_name,o.source_item_key AS key,o.source_details AS detail,
        o.is_available_in_source AS active, i.price_list_id AS file,{CONDITIONS} AS conditions
    FROM supplier_offers o JOIN offer_versions v ON v.id=o.current_version_id
    JOIN LATERAL (SELECT h.price_list_id FROM price_list_items h WHERE h.offer_id=o.id
        AND h.id>=o.identity_from_item AND h.is_primary AND h.price_list_id IS NOT NULL
        ORDER BY h.id DESC LIMIT 1) i ON true
    WHERE o.source_id=:sid AND o.source_details->>'profile'='valtec_public'
      AND (o.is_available_in_source OR o.source_details ? 'successor')
    """),
                dict(sid=sid),
            )
        ).mappings()
    ]
    links = {
        r["key"]: dict(source_details=r["detail"].copy(), values=dict(name=r["original_name"]))
        for r in rows
    }
    pairs(rows, links, price_id)
    changed = set()
    for r in rows:
        link = links[r["key"]]
        info = link["source_details"]
        if info == r["detail"]:
            continue
        name = link["values"]["name"]
        await conn.execute(
            update(offers)
            .where(offers.c.id == r["id"])
            .values(
                original_name=name,
                source_details=info,
                is_available_in_source=not info.get("successor"),
            )
        )
        dest = links[info["successor"]]["values"]["name"] if "successor" in info else name
        await conn.execute(
            update(products)
            .where(
                products.c.id == r["product_id"],
                products.c.attributes["identity_anchor"] == [str(sid), r["key"]],
                products.c.name == r["original_name"],
            )
            .values(name=dest)
        )
        changed.add(r["product_id"])
    return changed
