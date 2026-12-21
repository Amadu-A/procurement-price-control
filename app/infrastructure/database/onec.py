# app/infrastructure/database/onec.py
"""История закупок 1С и уточнение цен существующих заказов."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import insert, select, update
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncEngine

from app.domain.catalog import fingerprint, json_value
from app.domain.pricing import applies
from app.infrastructure.database.active_offers import active_offer
from app.infrastructure.database.jobs import Conflict, NotFound, log
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.schema import (
    mappings,
    observations,
    offers,
    products,
    requests,
    reviews,
    sources,
    suppliers,
    versions,
)


class OneCRepository:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def history(self, rows: list[dict], key: str, actor: str) -> dict:
        ident, signature = uuid4(), fingerprint(rows)
        async with self.engine.begin() as conn:
            await catalog_lock(conn, shared=True)
            first = await conn.scalar(
                upsert(requests)
                .values(
                    scope="purchase_history",
                    key=key,
                    request_hash=signature,
                    result_id=ident,
                )
                .on_conflict_do_nothing()
                .returning(requests.c.result_id)
            )
            if first is None:
                old = (
                    (
                        await conn.execute(
                            select(requests).where(
                                requests.c.scope == "purchase_history",
                                requests.c.key == key,
                            )
                        )
                    )
                    .mappings()
                    .one()
                )
                if old["request_hash"] != signature:
                    raise Conflict("Ключ идемпотентности уже использован с другими данными")
                return {"id": old["result_id"], "duplicate": True}
            saved = 0
            for row in rows:
                offer = (
                    (
                        await conn.execute(
                            select(
                                offers.c.supplier_id,
                                offers.c.source_id,
                                offers.c.product_id,
                                offers.c.source_item_key,
                            ).where(offers.c.id == row["offer_id"])
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if not offer or offer["supplier_id"] != row["supplier_id"]:
                    raise Conflict("Историческая цена не соответствует поставщику предложения")
                exists = (
                    await conn.execute(
                        select(observations.c.original_payload).where(
                            observations.c.source_id == offer["source_id"],
                            observations.c.external_id == row["external_id"],
                        )
                    )
                ).scalar_one_or_none()
                payload = json_value(row)
                if exists is not None:
                    if fingerprint(exists) != fingerprint(payload):
                        raise Conflict("Строка закупки уже существует с другими данными")
                    continue
                if not await conn.scalar(
                    select(mappings.c.id)
                    .where(
                        mappings.c.product_id == offer["product_id"],
                        mappings.c.onec_guid == row["onec_guid"],
                        mappings.c.onec_characteristic_guid.is_not_distinct_from(
                            row["characteristic_guid"]
                        ),
                        mappings.c.revoked_at.is_(None),
                    )
                    .limit(1)
                ):
                    raise Conflict("Для закупки нет подтверждённой связи с номенклатурой 1С")
                await conn.scalar(
                    select(sources.c.id)
                    .where(
                        sources.c.id == offer["source_id"],
                    )
                    .with_for_update()
                )
                version = uuid4()
                commercial = {
                    k: row[k]
                    for k in (
                        "price_with_vat",
                        "price_without_vat",
                        "vat_rate",
                        "currency",
                        "price_unit",
                        "price_quantity",
                        "organization_guid",
                        "contract_guid",
                    )
                }
                await conn.execute(
                    insert(versions).values(
                        id=version,
                        offer_id=row["offer_id"],
                        **commercial,
                        source_type="purchase_history",
                        vat_mode="included" if row["price_with_vat"] is not None else "excluded",
                        price_status="numeric",
                        value_hash=fingerprint(commercial),
                    )
                )
                await conn.execute(
                    insert(observations).values(
                        source_id=offer["source_id"],
                        offer_id=row["offer_id"],
                        offer_version_id=version,
                        source_item_key=offer["source_item_key"],
                        external_id=row["external_id"],
                        original_payload=payload,
                        is_primary=True,
                        observed_at=row["purchased_at"],
                    )
                )
                saved += 1
            await log(
                conn,
                "purchase_history",
                actor,
                "succeeded",
                object_id=ident,
                details={"saved": saved},
            )
            return {"id": ident, "saved": saved, "duplicate": False}

    async def review(self, data: dict, actor: str) -> dict:
        ident = uuid4()
        async with self.engine.begin() as conn:
            selectable = (
                (
                    await conn.execute(
                        select(
                            offers.c.id.label("offer_id"),
                            *[c for c in versions.c if c.name != "offer_id"],
                        )
                        .join(versions, offers.c.current_version_id == versions.c.id)
                        .join(products, offers.c.product_id == products.c.id)
                        .join(sources, offers.c.source_id == sources.c.id)
                        .join(suppliers, offers.c.supplier_id == suppliers.c.id)
                        .where(
                            active_offer(),
                            offers.c.id.in_([line["offer_id"] for line in data["lines"]]),
                            offers.c.supplier_id == data["supplier_id"],
                        )
                    )
                )
                .mappings()
                .all()
            )
            current = {row["offer_id"]: row for row in selectable}
            report = []
            for line in data["lines"]:
                offer = current.get(line["offer_id"])
                if offer is None:
                    raise Conflict("Предложение другого поставщика или отсутствует в каталоге")
                if not applies(dict(offer), data, datetime.now(UTC).date()):
                    raise Conflict("Цена неприменима к условиям заказа")
                for field in (
                    "currency",
                    "price_unit",
                    "price_quantity",
                    "payment_terms",
                    "delivery_terms",
                ):
                    if offer[field] is None or offer[field] != line[field]:
                        raise Conflict(f"Несопоставимые условия заказа ({field})")
                price = offer[line["price_basis"]]
                if price is None:
                    raise Conflict("Новая цена на налоговой базе заказа неизвестна")
                report.append({**line, "new_price": price, "offer_version_id": offer["id"]})
            snapshot = json_value({**data, "lines": report})
            await conn.execute(
                insert(reviews).values(
                    id=ident,
                    external_order_guid=data["external_order_guid"],
                    supplier_id=data["supplier_id"],
                    status="previewed",
                    snapshot=snapshot,
                )
            )
            await log(
                conn,
                "order_price_review",
                actor,
                "succeeded",
                object_id=ident,
                supplier_id=data["supplier_id"],
            )
            return {"id": ident, "hash": fingerprint(snapshot), **snapshot}

    async def confirm_review(self, ident: UUID, signature: str, actor: str) -> dict:
        async with self.engine.begin() as conn:
            row = (
                (await conn.execute(select(reviews).where(reviews.c.id == ident).with_for_update()))
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise NotFound("Проверка заказа не найдена")
            snapshot = row["snapshot"]
            if fingerprint(snapshot) != signature:
                raise Conflict("Предварительный расчёт не совпадает")
            if row["status"] != "confirmed":
                required = {
                    UUID(line["offer_id"]): UUID(line["offer_version_id"])
                    for line in snapshot["lines"]
                }
                current = dict(
                    (
                        await conn.execute(
                            select(offers.c.id, offers.c.current_version_id)
                            .join(products, offers.c.product_id == products.c.id)
                            .join(sources, offers.c.source_id == sources.c.id)
                            .join(suppliers, offers.c.supplier_id == suppliers.c.id)
                            .where(
                                active_offer(),
                                offers.c.id.in_(required),
                                offers.c.supplier_id == row["supplier_id"],
                            )
                            .with_for_update(of=offers)
                        )
                    )
                    .tuples()
                    .all()
                )
                if current != required:
                    raise Conflict("После проверки изменились цены или предложения")
                await conn.execute(
                    update(reviews).where(reviews.c.id == ident).values(status="confirmed")
                )
                await log(
                    conn,
                    "order_review_confirm",
                    actor,
                    "succeeded",
                    object_id=ident,
                    supplier_id=row["supplier_id"],
                )
            return {"id": ident, "status": "confirmed", **snapshot}
