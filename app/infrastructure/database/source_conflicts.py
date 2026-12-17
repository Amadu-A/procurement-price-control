# app/infrastructure/database/source_conflicts.py
"""Пакетная сверка кода внутри источника. Журнал и публикация используют одну транзакцию."""

import asyncio
from collections import defaultdict
from decimal import Decimal
from itertools import batched
from uuid import uuid4

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as upsert

from app.application.source_ports import SourceFormatError
from app.domain.catalog import fingerprint, json_value
from app.domain.product_identity import known
from app.domain.source_conflicts import limit_exceeded, same_item
from app.infrastructure.database.schema import offers, versions
from app.infrastructure.database.schema import source_conflicts as reviews


def item_key(row: dict) -> str:
    return row.get("source_key") or row["values"]["ens_number"]


def read_incoming(source, rows, historical, pending):
    """Держит в памяти лишь ключи, поля идентификации и причины проверки."""
    incoming = []
    duplicates = set()
    check = set()
    packaged = {}
    for row in rows:
        key = item_key(row)
        if key in historical:
            continue
        if row.get("duplicate_conflict"):
            duplicates.add(key)
        if row.get("check_duplicate"):
            check.add(key)
        if not row["primary"]:
            continue
        values = row["values"]
        if values.get("pack_quantity") is not None:
            packaged[key] = Decimal(str(values["pack_quantity"]))
        facts = known(
            dict(values, param=row["raw"].get("param"))
            if "ТЭР" in values["name"].upper()
            else values
        )
        context = {} if values.get("brand") else {"missing_order_brand": True}
        incoming.append(((source["id"], key), facts, context))
    if check:
        signatures = {}
        for row in rows:
            key = item_key(row)
            if key in check:
                signature = fingerprint(row["raw"])
                if signatures.setdefault(key, signature) != signature:
                    duplicates.add(key)
    if pending or duplicates:
        for (_, key), _, context in incoming:
            if key in duplicates:
                context["disagreements"] = {"duplicate": ["Один код", "Разные строки"]}
            elif key in pending:
                context["disagreements"] = {"pending": ["Ожидает решения", "Повторная публикация"]}
    return incoming, packaged


async def prepare(conn, source, rows, historical):
    pending = {
        r.source_item_key: r
        for r in await conn.execute(
            select(
                reviews.c.source_item_key, reviews.c.id, reviews.c.fingerprint, reviews.c.offer_id
            ).where(reviews.c.source_id == source["id"], reviews.c.decision.is_(None))
        )
    }
    incoming, packaged = await asyncio.to_thread(read_incoming, source, rows, historical, pending)
    if packaged:
        packs = {
            k: v
            for k, v in await conn.execute(
                select(offers.c.source_item_key, versions.c.pack_quantity)
                .join(versions, versions.c.id == offers.c.current_version_id)
                .where(offers.c.source_id == source["id"], versions.c.pack_quantity.is_not(None))
            )
        }
        for (_, k), _, context in incoming:
            if k in packs and k in packaged and packs[k] != packaged[k]:
                context.setdefault("disagreements", {})["pack_quantity"] = [
                    str(packs[k]),
                    str(packaged[k]),
                ]
    return incoming, pending


_BEFORE = text("""
    SELECT o.source_item_key AS key,o.id AS offer_id,o.product_id,v.id AS version_id,
        o.original_name AS name,o.original_brand AS brand,o.original_manufacturer AS manufacturer,
        o.supplier_article AS article,o.mpn_raw AS mpn,o.jde_number,o.ens_number,o.sku,
        v.listed_price,v.price_with_vat,v.price_without_vat,v.retail_price,v.wholesale_price,
        v.price_unit AS unit,v.pack_quantity,v.currency,i.raw,i.price_date,i.observed_at
    FROM supplier_offers o JOIN offer_versions v ON v.id=o.current_version_id
    LEFT JOIN LATERAL (
        SELECT l.original_payload raw,p.price_date,l.observed_at
        FROM price_list_items l JOIN price_lists p ON p.id=l.price_list_id
        WHERE l.offer_id=o.id AND l.is_primary AND l.price_list_id IS NOT NULL AND l.source_id=o.source_id
        ORDER BY l.id DESC LIMIT 1
    ) i ON true
    WHERE o.source_id=:source AND o.source_item_key=ANY(CAST(:keys AS text[]))
""")


def disputed_rows(rows, changes):
    selected = defaultdict(list)
    for row in rows:
        key = item_key(row)
        if key in changes:
            selected[key].append(row)
    return selected


async def separate(conn, source, rows, changes, facts, pending, price_id, total, absolute, percent):
    """Отличает доказанные редакции полей от спорных строк до записи предложений."""
    old = {}
    for keys in batched(changes, 1000):
        result = await conn.execute(_BEFORE, {"source": source["id"], "keys": list(keys)})
        old.update({r["key"]: dict(r) for r in result.mappings()})
    selected = await asyncio.to_thread(disputed_rows, rows, changes) if changes else {}
    records = []
    blocked = set()
    verified = {}
    same = set()
    for key, variants in selected.items():
        before = old.get(key, {})
        diff = changes[key]
        if before.get("raw") and (reason := same_item(before, variants[0], diff)):
            if "model" in diff:
                facts[key]["model"] = (
                    before["raw"].get("_identity", {}).get("model") or before["raw"]["model"]
                )
            verified[key] = reason
            continue
        blocked.add(key)
        if "pending" in diff and len(diff) > 1:
            del diff["pending"]
        evidence = json_value(
            {
                "before": before,
                "changes": diff,
                "rows": variants,
                "source_revision": source["revision"],
            }
        )
        signature = fingerprint(
            [
                before.get("version_id"),
                before.get("product_id"),
                [dict(r, row=None, primary=None) for r in evidence["rows"]],
                source["revision"],
            ]
        )
        previous = pending.get(key)
        repeated = previous and previous.fingerprint == signature
        if repeated:
            same.add(previous.id)
        records.append(
            dict(
                id=previous.id if repeated else uuid4(),
                source_id=source["id"],
                source_item_key=key,
                price_list_id=price_id,
                offer_id=before.get("offer_id"),
                product_id=before.get("product_id"),
                version_id=before.get("version_id"),
                fingerprint=signature,
                revision=uuid4(),
                evidence=evidence,
            )
        )
    if limit_exceeded(len(records), total, absolute, percent):
        raise SourceFormatError(
            f"Массовое расхождение кодов: {len(records)} из {total}. Пределы {absolute} и {percent:g}%. Предыдущий прайс сохранён"
        )
    full = source["full_catalog"] or source["kind"] == "openapi"
    for state, ids in (
        ("superseded", [p.id for k, p in pending.items() if k in blocked and p.id not in same]),
        ("expired", [p.id for k, p in pending.items() if k not in blocked and full]),
    ):
        if ids:
            await conn.execute(
                update(reviews)
                .where(reviews.c.id.in_(ids))
                .values(decision=state, decided_at=func.clock_timestamp(), actor="import")
            )
    for batch in batched(records, 500):
        stmt = upsert(reviews).values(list(batch))
        await conn.execute(
            stmt.on_conflict_do_update(
                index_elements=[reviews.c.id],
                set_={
                    field: stmt.excluded[field]
                    for field in ("price_list_id", "revision", "evidence")
                },
            )
        )
        # Код присутствует. Блокируем применение старой версии, не заменяя её новой ценой.
        await conn.execute(
            update(offers)
            .where(offers.c.id.in_([r["offer_id"] for r in batch if r["offer_id"]]))
            .values(is_available_in_source=False, last_seen_at=func.now(), updated_at=func.now())
        )
    return blocked, verified
