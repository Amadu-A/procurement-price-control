# app/infrastructure/database/matching_audit/data.py
"""Снимок состава и чтение первичных доказательств короткими транзакциями."""

from collections import Counter, defaultdict
from contextlib import asynccontextmanager
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.domain.catalog import fingerprint
from app.domain.characteristics import Dictionary, install
from app.infrastructure.database.active_offers import active_offer, active_offer_sql
from app.infrastructure.database.matching_audit.blocks import candidates
from app.infrastructure.database.matching_audit.proof import prepare
from app.infrastructure.database.schema import offers
from app.infrastructure.database.term_registry import snapshot


@asynccontextmanager
async def reading(engine: AsyncEngine):
    async with engine.begin() as conn:
        await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        await conn.execute(text("SET LOCAL statement_timeout='150s'"))
        await conn.execute(text("SET LOCAL lock_timeout='3s'"))
        await conn.execute(text("SET LOCAL max_parallel_workers_per_gather=0"))
        yield conn


async def revision(conn: AsyncConnection) -> dict:
    header = dict(
        (
            await conn.execute(
                text("""
        SELECT pg_current_snapshot()::text snapshot,
               (SELECT revision FROM catalog_cache_revision) revision,
               (SELECT version_num FROM alembic_version) schema_revision,
               count(*) prices, max(accepted_at)::text accepted_at,
               md5(string_agg(id::text,',' ORDER BY id) FILTER(WHERE is_current)) catalog_hash
        FROM price_lists""")
            )
        )
        .mappings()
        .one()
    )
    registry = Dictionary.from_snapshot(await snapshot(conn))
    install(registry)
    header["dictionary"] = registry.revision
    return header


def unchanged(before: dict, after: dict) -> bool:
    return all(v == after[k] for k, v in before.items() if k != "snapshot")


async def scan(engine: AsyncEngine, stats: dict):
    """Получаем только компактные ключи. К моменту расчёта блоков транзакция уже закрыта."""
    async with reading(engine) as conn:
        stats["before"] = await revision(conn)
        stmt = select(
            offers.c.id,
            offers.c.product_id,
            offers.c.supplier_id,
            offers.c.supplier_article,
            offers.c.mpn_raw,
            offers.c.original_name,
        ).where(active_offer(joined=False))
        result = await conn.stream(stmt.execution_options(yield_per=10000))
        batches = [batch async for batch in result.mappings().partitions(10000)]
    cards = {}
    more = defaultdict(list)
    suppliers = set()
    products = {}
    controls = set()

    def feed():
        while batches:
            for row in batches.pop():
                oid, pid = str(row["id"]), str(row["product_id"])
                products[oid] = pid
                suppliers.add(row["supplier_id"])
                if pid in cards:
                    more[pid].append(oid)
                else:
                    cards[pid] = oid
                if any(
                    code in str(row.get(k) or "").upper()
                    for k in ("supplier_article", "mpn_raw", "original_name")
                    for code in ("850CL020045", "ABC00051")
                ):
                    controls.add(pid)
                yield dict(row)

    blocks = list(candidates(feed(), stats.setdefault("blocks", {})))
    selected = {products[oid] for _, ids in blocks for oid in ids} | more.keys() | controls
    stats["active"] = dict(offers=len(products), products=len(cards), suppliers=len(suppliers))
    needed = {cards[pid] for pid in selected}
    for ids in more.values():
        needed.update(ids)
    print(
        "Ключи", stats["active"], "Группы отбора", len(blocks), "Подробно", len(needed), flush=True
    )
    return blocks, needed, set(more), controls


# Цены берём из текущей версии. Технические факты восстанавливаем из последней первичной
# строки прайса с учётом смены исполнения. Более новый ответ API может содержать лишь цены.
_DETAILS = """
SELECT o.id,o.supplier_id,o.product_id,o.source_id,o.source_item_key,
       o.supplier_article,o.original_name,o.mpn_raw,o.sku,o.ens_number,o.jde_number,
       o.original_manufacturer,o.original_brand,o.first_seen_at, o.identity_from_item,
       o.source_group_path,o.characteristic_extraction,
       s.name supplier,src.code source,src.config->>'parser' AS parser,
       p.mpn card_mpn,p.name card_name, i.id item_id, i.price_list_id,
       i.sheet_name,i.row_number,i.original_payload,pl.price_date,to_jsonb(v) version
FROM supplier_offers o JOIN products p ON p.id=o.product_id
JOIN suppliers s ON s.id=o.supplier_id JOIN supplier_sources src ON src.id=o.source_id
JOIN offer_versions v ON v.id=o.current_version_id
LEFT JOIN LATERAL (
    SELECT id, price_list_id, sheet_name,row_number,original_payload
    FROM price_list_items
    WHERE offer_id=o.id AND source_id=o.source_id AND is_primary AND price_list_id IS NOT NULL
          AND id>=o.identity_from_item
    ORDER BY id DESC LIMIT 1
) i ON true LEFT JOIN price_lists pl ON pl.id=i.price_list_id
WHERE o.id=ANY(CAST(:ids AS uuid[])) AND """
_IDS = ("id", "product_id", "supplier_id", "source_id", "price_list_id")


def member(record: dict) -> dict:
    for key in _IDS:
        if record.get(key) is not None:
            record[key] = str(record[key])
    entry = prepare(record)
    entry.pop("characteristic_extraction", None)
    if raw := entry.get("original_payload"):
        # После разбора достаточно отпечатка для проверки точного повтора.
        entry["original_payload"] = {
            "digest": fingerprint(raw),
            "_previous_product_id": raw.get("_previous_product_id"),
        }
    entry["currency"] = entry["version"].get("currency")
    entry["version_id"] = entry.pop("version")["id"]
    return entry


async def details(engine: AsyncEngine, ids: set[str], stats: dict, *, historical=False):
    collected = {}
    observed = stats.setdefault("observed", Counter())
    ordered = [UUID(i) for i in sorted(ids)]
    bound = text(
        _DETAILS + ("NOT (" + active_offer_sql() + ")" if historical else active_offer_sql())
    )
    for pos in range(0, len(ordered), 1200):
        batch = ordered[pos : pos + 1200]
        async with reading(engine) as conn:
            data = (await conn.execute(bound, dict(ids=batch))).mappings().all()
        if len(data) != len(batch):
            raise RuntimeError("За время проверки изменился состав предложений")
        for record in data:
            row = member(dict(record))
            collected[row["id"]] = row
            if historical:
                observed["historic_loaded"] += 1
                continue
            observed["loaded"] += 1
            observed["missing_payload"] += int(not row["original_payload"])
            for k in ("vlm_verified", "vlm_rejected"):
                observed[k] += row[k]
        if pos % 24000 == 0:
            print(
                "История" if historical else "Наблюдения", len(collected), "/", len(ids), flush=True
            )
    return collected


async def prior(engine: AsyncEngine, cards: set[str], stats: dict):
    async with reading(engine) as conn:
        ids = await conn.execute(
            text(f"""
            SELECT o.id,o.product_id FROM supplier_offers o JOIN products p ON p.id=o.product_id
            JOIN suppliers s ON s.id=o.supplier_id JOIN supplier_sources src ON src.id=o.source_id
            WHERE p.archived_at IS NULL AND o.current_version_id IS NOT NULL
            AND NOT ({active_offer_sql()})""")
        )
        wanted = {str(oid) for oid, pid in ids if str(pid) in cards}
    history = defaultdict(list)
    for row in (await details(engine, wanted, stats, historical=True)).values():
        history[row["product_id"]].append(row)
    return history
