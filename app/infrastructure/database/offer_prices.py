# app/infrastructure/database/offer_prices.py
"""Публикация выборочной цены и восстановление из принятых наблюдений PostgreSQL."""

from datetime import datetime
from time import monotonic
from uuid import UUID, uuid4

from sqlalchemy import insert, select, text, update

from app.application.vi_openapi import ADAPTER, MOSCOW
from app.infrastructure.database.active_offers import active_offer
from app.infrastructure.database.characteristics import refresh_products
from app.infrastructure.database.imports import (
    commercial_hash,
    latest,
    observed_quotes,
    price_record,
    quote_terms,
)
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.schema import (
    observations,
    offers,
    products,
    sources,
    suppliers,
    versions,
)
from app.infrastructure.database.vi_publish import publish_page

# Индекс последних исходных строк позволяет найти предыдущую корректную цену даже при пропуске в новом файле.
_RECOVERY = text("""
    SELECT o.id AS offer_id, o.source_item_key AS sku, v.value_hash, original.*
    FROM supplier_offers o
    JOIN offer_versions v ON v.id = o.current_version_id
    JOIN LATERAL (
        SELECT i.observed_at, p.value::numeric AS price, upper(btrim(i.original_payload->>'currencyId')) AS currency
        FROM price_list_items i
        CROSS JOIN LATERAL (SELECT btrim(i.original_payload->>'price') AS value) p
        WHERE i.offer_id = o.id AND i.id >= o.identity_from_item AND i.source_id = o.source_id AND i.is_primary AND i.price_list_id IS NOT NULL
          AND upper(btrim(i.original_payload->>'currencyId')) ~ '^[A-Z]{3}$'
          AND CASE WHEN p.value ~ '^[+]?[0-9]{1,16}([.][0-9]{1,8})?$' THEN p.value::numeric > 0 ELSE false END
        ORDER BY i.id DESC LIMIT 1
    ) original ON true
    WHERE o.source_id = :source_id AND o.vi_state IS NULL
""")
_SWITCH = text("""
    UPDATE supplier_offers o SET current_version_id = p.version_id
    FROM unnest(CAST(:ids AS uuid[]), CAST(:versions AS uuid[])) AS p(offer_id,version_id)
    WHERE o.id = p.offer_id
""")


class OfferPrices:
    def __init__(self, imports) -> None:
        self.imports = imports
        self.jobs = imports.jobs
        self.engine = self.jobs.engine

    @staticmethod
    def target(source_id: UUID, offer_id: UUID):
        return (
            offers.c.source_id == source_id,
            offers.c.id == offer_id,
            active_offer(),
        )

    async def sku(self, source_id: UUID, offer_id: UUID) -> str:
        async with self.engine.connect() as conn:
            sku = await conn.scalar(
                select(offers.c.sku)
                .join(products, products.c.id == offers.c.product_id)
                .join(sources, sources.c.id == offers.c.source_id)
                .join(suppliers, suppliers.c.id == offers.c.supplier_id)
                .where(*self.target(source_id, offer_id))
            )
            if not sku:
                raise Conflict("Действующее предложение OpenAPI не найдено")
            return sku

    async def save(
        self, job: dict, source: dict, sku: str, product: dict, observed_at: datetime
    ) -> None:
        region = source["config"].get("region_id", MOSCOW)
        async with self.engine.begin() as conn:
            await catalog_lock(conn)
            await self.imports.lock_revision(conn, job, source)
            current = (
                (
                    await conn.execute(
                        select(
                            versions, offers.c.vi_state, offers.c.updated_at.label("offer_updated")
                        )
                        .join(offers, offers.c.current_version_id == versions.c.id)
                        .join(products, products.c.id == offers.c.product_id)
                        .join(sources, sources.c.id == offers.c.source_id)
                        .join(suppliers, suppliers.c.id == offers.c.supplier_id)
                        .where(*self.target(source["id"], job["offer_id"]), offers.c.sku == sku)
                        .with_for_update(of=offers)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if current is None or source["adapter"] != ADAPTER:
                raise Conflict("Предложение или настройки OpenAPI изменились")
            if current["offer_updated"] > observed_at:
                raise Conflict("Уже получены более свежие данные ВИ")
            if current["vi_state"] is not None:
                summary = await publish_page(
                    conn,
                    self.imports.publisher,
                    source,
                    job["id"],
                    sku,
                    {sku: product},
                    observed_at,
                    manual=True,
                )
                await self.jobs.finish(
                    conn,
                    job,
                    summary=dict(
                        summary, sku=sku, region_id=region, observed_at=observed_at.isoformat()
                    ),
                )
                return
            commercial = {
                k: v
                for k, v in current.items()
                if k
                not in {"id", "offer_id", "value_hash", "created_at", "vi_state", "offer_updated"}
            }
            extra = quote_terms(commercial, product, sku, region)
            signature = commercial_hash(commercial, extra)
            version_id = current["id"]
            changed = signature != current["value_hash"]
            if changed:
                version_id = uuid4()
                await conn.execute(
                    insert(versions).values(
                        id=version_id,
                        offer_id=job["offer_id"],
                        value_hash=signature,
                        created_at=observed_at,
                        **commercial,
                    )
                )
                await conn.execute(
                    update(offers)
                    .where(offers.c.id == job["offer_id"])
                    .values(current_version_id=version_id, updated_at=observed_at)
                )
            await conn.execute(
                insert(observations).values(
                    source_id=source["id"],
                    offer_id=job["offer_id"],
                    offer_version_id=version_id,
                    price_list_id=None,
                    external_id=str(job["id"]),
                    source_item_key=sku,
                    source_url=source["url"].rstrip("/") + "/v1/products",
                    observed_at=observed_at,
                    is_primary=True,
                    original_payload={
                        "products": product,
                        "quote_region_id": region,
                        "quote_observed_at": observed_at.isoformat(),
                    },
                )
            )
            product_id = await conn.scalar(
                select(offers.c.product_id).where(offers.c.id == job["offer_id"])
            )
            await refresh_products(conn, [product_id])
            await self.jobs.finish(
                conn,
                job,
                summary={
                    "sku": sku,
                    "region_id": region,
                    "observed_at": observed_at.isoformat(),
                    "new_versions": int(changed),
                },
            )

    async def restore(self, source_id: UUID, batch_size: int) -> dict:
        started = monotonic()
        checked = created = 0
        async with self.engine.begin() as conn:
            await catalog_lock(conn)
            source = (
                (
                    await conn.execute(
                        select(sources).where(sources.c.id == source_id).with_for_update()
                    )
                )
                .mappings()
                .one()
            )
            snapshot = await latest(conn, source_id)
            if source["adapter"] != ADAPTER or not snapshot:
                raise Conflict("Для восстановления нужна принятая выгрузка OpenAPI")
            region = source["config"].get("region_id", MOSCOW)
            quotes = {
                r.offer_id: r
                for r in await conn.execute(observed_quotes(source_id))
                if r.region == region
            }
            base = price_record(
                {"price_flags": {"listed_price": "numeric"}, "vat_mode": "unknown"}, "price_list"
            )
            async with conn.stream(_RECOVERY, {"source_id": source_id}) as stream:
                async for batch in stream.partitions(min(batch_size, 2000)):
                    fresh = []
                    for row in batch:
                        commercial = {
                            **base,
                            "listed_price": row.price,
                            "currency": "RUB" if row.currency == "RUR" else row.currency,
                        }
                        date = row.observed_at
                        extra = None
                        if observed := quotes.get(row.offer_id):
                            extra = quote_terms(commercial, observed.product, row.sku, region)
                            date = max(date, observed.observed_at)
                        signature = commercial_hash(commercial, extra)
                        if signature != row.value_hash:
                            fresh.append(
                                {
                                    "id": uuid4(),
                                    "offer_id": row.offer_id,
                                    "value_hash": signature,
                                    "created_at": date,
                                    **commercial,
                                }
                            )
                    if fresh:
                        await conn.execute(insert(versions), fresh)
                        await conn.execute(
                            _SWITCH,
                            {
                                "ids": [r["offer_id"] for r in fresh],
                                "versions": [r["id"] for r in fresh],
                            },
                        )
                    checked += len(batch)
                    created += len(fresh)
            member = (
                select(observations.c.offer_id)
                .where(
                    observations.c.price_list_id == snapshot["id"],
                    observations.c.is_primary,
                    observations.c.offer_id == offers.c.id,
                )
                .exists()
            )
            membership_changes = 0
            for available, condition in ((False, ~member), (True, member)):
                result = await conn.execute(
                    update(offers)
                    .where(
                        offers.c.source_id == source_id,
                        offers.c.is_available_in_source != available,
                        offers.c.vi_state.is_(None),
                        condition,
                    )
                    .values(is_available_in_source=available)
                )
                membership_changes += result.rowcount
        return {
            "checked": checked,
            "new_versions": created,
            "membership_changes": membership_changes,
            "snapshot_id": str(snapshot["id"]),
            "seconds": round(monotonic() - started, 3),
        }
