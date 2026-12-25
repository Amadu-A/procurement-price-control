# app/infrastructure/database/procurement.py
"""Транзакции проработки потребности и неизменяемые снимки заказов."""

from collections import defaultdict
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import and_, delete, func, insert, or_, select, true, update
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.application.procurement import calculate
from app.application.vi_openapi import MOSCOW
from app.domain import currency
from app.domain.catalog import fingerprint, json_value, normalized
from app.domain.pricing import plan_units
from app.domain.specification_quantities import OrderUnits
from app.infrastructure.database.active_offers import active_offer
from app.infrastructure.database.agreements import AgreementRepository
from app.infrastructure.database.catalog import (
    CurrentPrices,
    currency_columns,
    like,
    price_observations,
)
from app.infrastructure.database.jobs import Conflict, NotFound, log
from app.infrastructure.database.product_identity import canonical_id, catalog_lock
from app.infrastructure.database.schema import (
    allocations,
    candidates,
    items,
    manufacturers,
    mappings,
    offers,
    plan_items,
    plans,
    products,
    requests,
    sessions,
    sources,
    suppliers,
    versions,
)


class ProcurementRepository:
    def __init__(self, engine: AsyncEngine, agreements: AgreementRepository) -> None:
        self.engine = engine
        self.agreements = agreements

    async def create(self, request: dict, actor: str) -> dict:
        async with self.engine.begin() as conn:
            await catalog_lock(conn, shared=True)
            await self.serialize_need(conn, request["external_need_id"])
            ident = uuid4()
            key = fingerprint(request)
            data = {k: v for k, v in request.items() if k != "items"}
            result = await conn.scalar(
                upsert(sessions)
                .values(
                    id=ident,
                    status="draft",
                    revision=1,
                    request_hash=key,
                    initiated_by=actor,
                    **data,
                )
                .on_conflict_do_nothing(
                    index_elements=[sessions.c.external_need_id, sessions.c.external_revision],
                )
                .returning(sessions.c.id)
            )
            if not result:
                old = (
                    (
                        await conn.execute(
                            select(sessions).where(
                                sessions.c.external_need_id == data["external_need_id"],
                                sessions.c.external_revision == data["external_revision"],
                            )
                        )
                    )
                    .mappings()
                    .one()
                )
                if old["request_hash"] != key:
                    raise Conflict("Версия потребности уже получена с другими данными")
                return dict(old)
            serialized = []
            for need in request["items"]:
                row = {k: v for k, v in need.items() if k not in {"name", "quantity", "unit"}}
                serialized.append(
                    {
                        **row,
                        "id": uuid4(),
                        "session_id": ident,
                        "original_name": need["name"],
                        "required_quantity": need["quantity"],
                        "unit_code": need["unit"],
                        "original_payload": json_value(need),
                    }
                )
            await conn.execute(insert(items), serialized)
            await log(conn, "need_create", actor, "succeeded", object_id=ident)
            return await self.session(conn, ident)

    @staticmethod
    async def session(conn: AsyncConnection, ident: UUID, *, lock: bool = False) -> dict:
        stmt = select(sessions).where(sessions.c.id == ident)
        if lock:
            stmt = stmt.with_for_update()
        result = (await conn.execute(stmt)).mappings().one_or_none()
        if result is None:
            raise NotFound("Потребность не найдена")
        return dict(result)

    @staticmethod
    async def serialize_need(conn: AsyncConnection, external_need_id: str) -> None:
        await conn.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtextextended(
                        "procurement:" + external_need_id,
                        0,
                    )
                )
            )
        )

    async def verify_need_revision(self, conn: AsyncConnection, session: dict) -> None:
        others = sessions.c.external_need_id == session["external_need_id"]
        if await conn.scalar(
            select(sessions.c.id)
            .where(
                others,
                sessions.c.id != session["id"],
                or_(
                    sessions.c.created_at > session["created_at"], sessions.c.status == "confirmed"
                ),
            )
            .limit(1)
        ):
            raise Conflict("Есть более свежая потребность или неподтверждённые 1С заказы")
        prior = (
            await conn.execute(
                select(
                    items.c.external_line_id,
                    (
                        items.c.already_ordered_quantity
                        + func.sum(allocations.c.allocated_quantity)
                    ).label("ordered"),
                )
                .join(sessions, sessions.c.id == items.c.session_id)
                .join(allocations, allocations.c.item_id == items.c.id)
                .where(others, sessions.c.id != session["id"], sessions.c.status == "completed")
                .group_by(items.c.id)
            )
        ).all()
        if prior:
            current = dict(
                (
                    await conn.execute(
                        select(
                            items.c.external_line_id,
                            items.c.already_ordered_quantity,
                        ).where(items.c.session_id == session["id"])
                    )
                )
                .tuples()
                .all()
            )
            if any(line in current and current[line] < count for line, count in prior):
                raise Conflict("Версия потребности не учитывает подтверждённые заказы 1С")

    @staticmethod
    def writable(record: dict, revision: int | None = None) -> None:
        if record["status"] in {"confirmed", "completed"}:
            raise Conflict("Выбор зафиксирован. Используйте новую версию потребности")
        if revision is not None and revision != record["revision"]:
            raise Conflict("Ревизия изменилась. Обновите потребность")

    async def match(self, ident: UUID, actor: str) -> dict:
        async with self.engine.begin() as conn:
            await catalog_lock(conn, shared=True)
            session = await self.session(conn, ident, lock=True)
            self.writable(session)
            all_lines = (
                (await conn.execute(select(items).where(items.c.session_id == ident)))
                .mappings()
                .all()
            )
            await conn.execute(
                delete(allocations).where(allocations.c.item_id.in_([r["id"] for r in all_lines]))
            )
            await conn.execute(
                delete(candidates).where(candidates.c.item_id.in_([r["id"] for r in all_lines]))
            )
            results = []
            prices = CurrentPrices(conn, target=session["comparison_currency"])
            for line in all_lines:
                found = await self.local_candidates(conn, dict(line), prices)
                results.append({"line": dict(line), "candidates": found})
            revision = await self.revise(conn, ident)
            await log(conn, "need_match", actor, "succeeded", object_id=ident)
            return {"id": ident, "revision": revision, "items": results}

    async def local_candidates(
        self, conn: AsyncConnection, line: dict, prices: CurrentPrices | None = None
    ) -> list[dict]:
        mapped = select(mappings.c.product_id).where(
            mappings.c.onec_guid == line["onec_guid"],
            mappings.c.revoked_at.is_(None),
            mappings.c.onec_characteristic_guid.is_not_distinct_from(
                line["onec_characteristic_guid"]
            ),
        )
        sku = line["article"] or line["candidate_article"]
        part = bool(sku and line["manufacturer"])
        article_filter = (
            or_(
                *[
                    offers.c[key] == sku
                    for key in (
                        "supplier_article",
                        "ens_number",
                        "jde_number",
                        "sku",
                    )
                ]
            )
            if sku
            else False
        )
        mapped_filter = products.c.id.in_(mapped) if line["onec_guid"] else False
        maker_filter = (
            manufacturers.c.normalized_name == normalized(line["manufacturer"]) if part else False
        )
        mpn_filter = (
            and_(maker_filter, products.c.normalized_mpn == normalized(sku)) if part else False
        )
        name_filter = products.c.name.ilike(like(line["original_name"]), escape="\\")
        rows = (
            (
                await conn.execute(
                    select(
                        products.c.id.label("product_id"),
                        products.c.name,
                        offers.c.id.label("offer_id"),
                        offers.c.current_version_id,
                        offers.c.supplier_id,
                        suppliers.c.name.label("supplier_name"),
                        *currency_columns(),
                        offers.c.source_details,
                        versions.c.price_status,
                        versions.c.source_terms,
                        versions.c.vat_mode,
                        versions.c.listed_price,
                        versions.c.retail_price,
                        versions.c.wholesale_price,
                        versions.c.price_without_vat,
                        versions.c.price_with_vat,
                        versions.c.currency,
                        versions.c.price_unit,
                        versions.c.price_quantity,
                        versions.c.pack_quantity,
                        mapped_filter.label("mapped")
                        if line["onec_guid"]
                        else func.bool_or(False).over().label("mapped"),
                        mpn_filter.label("exact_mpn")
                        if part
                        else func.bool_or(False).over().label("exact_mpn"),
                    )
                    .join(offers, offers.c.product_id == products.c.id)
                    .join(suppliers, offers.c.supplier_id == suppliers.c.id)
                    .join(versions, offers.c.current_version_id == versions.c.id)
                    .join(sources, sources.c.id == offers.c.source_id)
                    .outerjoin(manufacturers, products.c.manufacturer_id == manufacturers.c.id)
                    .where(
                        active_offer(),
                        or_(mapped_filter, mpn_filter, article_filter, name_filter),
                    )
                    .order_by(
                        func.coalesce(mapped_filter, False).desc(),
                        func.coalesce(mpn_filter, False).desc(),
                        products.c.name,
                        offers.c.id,
                    )
                    .limit(40)
                )
            )
            .mappings()
            .all()
        )
        values, response = [], []
        prices = prices or CurrentPrices(conn)
        for record in rows:
            row = await prices.current(dict(record))
            terms = row.get("source_terms") or {}
            for key in (
                "supplier_inn",
                "series",
                "parser_profile",
                "price_status",
                "source_terms",
                "vat_mode",
                "listed_price",
                "retail_price",
                "wholesale_price",
                "price_without_vat",
                "source_details",
                "price_date",
            ):
                row.pop(key, None)
            if terms.get("valuation"):
                row["valuation"] = terms["valuation"]
            method = (
                "onec_mapping"
                if row["mapped"]
                else "manufacturer_mpn"
                if row["exact_mpn"]
                else "article_or_text"
            )
            level = "exact" if row["mapped"] else "candidate"
            entry = {
                "id": uuid4(),
                "item_id": line["id"],
                "product_id": row["product_id"],
                "offer_version_id": row["current_version_id"],
                "match_method": method,
                "match_status": level,
                "evidence": {"method": method},
            }
            values.append(entry)
            response.append({**row, **entry})
        if values:
            await conn.execute(insert(candidates), values)
        return response

    @staticmethod
    async def revise(conn: AsyncConnection, ident: UUID) -> int:
        return await conn.scalar(
            update(sessions)
            .where(sessions.c.id == ident)
            .values(
                status="draft",
                revision=sessions.c.revision + 1,
                preview=None,
                updated_at=func.now(),
            )
            .returning(sessions.c.revision)
        )

    async def allocate(
        self, ident: UUID, revision: int, selections: list[dict], actor: str
    ) -> dict:
        async with self.engine.begin() as conn:
            await catalog_lock(conn, shared=True)
            session = await self.session(conn, ident, lock=True)
            self.writable(session, revision)
            ids = [entry["candidate_id"] for entry in selections]
            if len(ids) != len(set(ids)):
                raise Conflict("Предложение выбрано повторно")
            results = (
                (
                    await conn.execute(
                        select(
                            candidates,
                            items.c.required_quantity,
                            items.c.already_ordered_quantity,
                        )
                        .join(items, items.c.id == candidates.c.item_id)
                        .join(offers, offers.c.current_version_id == candidates.c.offer_version_id)
                        .join(products, products.c.id == offers.c.product_id)
                        .join(sources, sources.c.id == offers.c.source_id)
                        .join(suppliers, suppliers.c.id == offers.c.supplier_id)
                        .where(
                            items.c.session_id == ident,
                            candidates.c.id.in_(ids),
                            candidates.c.product_id == offers.c.product_id,
                            active_offer(),
                        )
                    )
                )
                .mappings()
                .all()
            )
            found = {r["id"]: r for r in results}
            totals = defaultdict(Decimal)
            records = []
            for choice in selections:
                row = found.get(choice["candidate_id"])
                if row is None:
                    raise Conflict("Предложение недоступно для этой потребности. Повторите подбор")
                totals[row["item_id"]] += choice["quantity"]
                if (
                    totals[row["item_id"]]
                    > row["required_quantity"] - row["already_ordered_quantity"]
                ):
                    raise Conflict("Распределённое количество превышает остаток потребности")
                records.append(
                    {
                        "id": uuid4(),
                        "item_id": row["item_id"],
                        "candidate_id": row["id"],
                        "offer_version_id": row["offer_version_id"],
                        "allocated_quantity": choice["quantity"],
                        "excess_confirmed": choice["excess_confirmed"],
                    }
                )
            await conn.execute(
                delete(allocations).where(
                    allocations.c.item_id.in_(
                        select(items.c.id).where(items.c.session_id == ident),
                    )
                )
            )
            await conn.execute(insert(allocations), records)
            fresh = await self.revise(conn, ident)
            await log(conn, "need_allocate", actor, "succeeded", object_id=ident)
            return {"id": ident, "revision": fresh}

    async def build_preview(self, conn: AsyncConnection, session: dict, options: dict) -> dict:
        listed, api = price_observations(offers, specification=True, current_version=True)
        rows = [
            dict(r)
            for r in (
                await conn.execute(
                    select(
                        allocations.c.id.label("allocation_id"),
                        allocations.c.allocated_quantity,
                        allocations.c.excess_confirmed,
                        allocations.c.offer_version_id,
                        items.c.unit_code,
                        items.c.id.label("item_id"),
                        items.c.external_line_id,
                        items.c.onec_guid,
                        items.c.onec_characteristic_guid,
                        items.c.required_delivery_date,
                        candidates.c.match_status,
                        offers.c.supplier_id,
                        offers.c.product_id,
                        offers.c.source_id,
                        offers.c.supplier_article,
                        offers.c.source_group_path,
                        offers.c.original_name,
                        offers.c.source_details,
                        suppliers.c.name.label("supplier_name"),
                        suppliers.c.onec_guid.label("supplier_onec_guid"),
                        products.c.manufacturer_id,
                        products.c.unit.label("product_unit"),
                        sources.c.kind.label("source_kind"),
                        sources.c.config["region_id"].astext.label("region_id"),
                        offers.c.vi_state["unconfirmed"].as_boolean().label("vi_unconfirmed"),
                        func.coalesce(api.c.quote_unit, listed.c.source_unit).label("source_unit"),
                        func.coalesce(listed.c.catalog_parameters, api.c.quote_parameters).label(
                            "catalog_parameters"
                        ),
                        listed.c.vat_by_field,
                        listed.c.purchase_price_field,
                        offers.c.sku,
                        api.c.quote_sku,
                        api.c.observed_wholesale,
                        listed.c.adl_terms,
                        listed.c.price_date,
                        *currency_columns(),
                        api.c.quote_region,
                        and_(api.c.quote_region == MOSCOW, versions.c.currency == "RUB").label(
                            "quote_currency_confirmed"
                        ),
                        api.c.quote_seen,
                        *[col for col in versions.c if col.name not in {"id", "offer_id"}],
                    )
                    .join(items, items.c.id == allocations.c.item_id)
                    .join(candidates, candidates.c.id == allocations.c.candidate_id)
                    .join(versions, versions.c.id == allocations.c.offer_version_id)
                    .join(offers, offers.c.id == versions.c.offer_id)
                    .join(sources, sources.c.id == offers.c.source_id)
                    .outerjoin(listed, true())
                    .outerjoin(api, true())
                    .join(suppliers, suppliers.c.id == offers.c.supplier_id)
                    .join(products, products.c.id == offers.c.product_id)
                    .where(
                        items.c.session_id == session["id"],
                        active_offer(),
                        candidates.c.product_id == offers.c.product_id,
                        offers.c.current_version_id == versions.c.id,
                    )
                    .order_by(allocations.c.id)
                    .with_for_update(of=[offers, suppliers])
                )
            ).mappings()
        ]
        count = await conn.scalar(
            select(func.count())
            .select_from(allocations)
            .join(
                items,
                items.c.id == allocations.c.item_id,
            )
            .where(items.c.session_id == session["id"])
        )
        if not rows or len(rows) != count:
            raise Conflict(
                "Состав или цена предложения изменились. Повторите подбор и распределение"
            )
        runtime = {
            **options,
            **{
                k: session[k]
                for k in (
                    "organization_guid",
                    "project_code",
                    "tax_comparison_mode",
                    "comparison_currency",
                )
            },
            "date": currency.today(),
        }
        if runtime.get("contract_guid"):
            runtime["contract_guid"] = UUID(str(runtime["contract_guid"]))
        effective = await self.agreements.effective_rules(conn, {r["supplier_id"] for r in rows})
        prices = CurrentPrices(conn, target=runtime["comparison_currency"])
        prices.day = runtime["date"]
        orders = [plan_units(r["allocated_quantity"], r["unit_code"], r) for r in rows]
        for i, order in enumerate(orders):
            quantity = order.tariff_quantity if isinstance(order, OrderUnits) else None
            rows[i] = await prices.current(rows[i], quantity=quantity)
        return calculate(rows, effective, runtime, orders=orders)

    async def preview(self, ident: UUID, revision: int, options: dict, actor: str) -> dict:
        async with self.engine.begin() as conn:
            await catalog_lock(conn, shared=True)
            session = await self.session(conn, ident, lock=True)
            self.writable(session, revision)
            data = await self.build_preview(conn, session, options)
            saved = {"options": options, "hash": fingerprint([options, data]), **data}
            await conn.execute(
                update(sessions)
                .where(sessions.c.id == ident)
                .values(
                    status="previewed",
                    preview=saved,
                    updated_at=func.now(),
                )
            )
            await log(conn, "need_preview", actor, "succeeded", object_id=ident)
            return {"revision": revision, **saved}

    async def confirm(self, ident: UUID, revision: int, submitted_hash: str, actor: str) -> dict:
        async with self.engine.begin() as conn:
            await catalog_lock(conn, shared=True)
            current = await self.session(conn, ident)
            await self.serialize_need(conn, current["external_need_id"])
            session = await self.session(conn, ident, lock=True)
            previous = session["preview"]
            if (
                not previous
                or session["revision"] != revision
                or previous["hash"] != submitted_hash
            ):
                raise Conflict("Предварительный расчёт устарел")
            if session["status"] in {"confirmed", "completed"}:
                return {"id": ident, "plans": await self.order_plans(conn, ident)}
            await self.verify_need_revision(conn, session)
            fresh = await self.build_preview(conn, session, previous["options"])
            if fingerprint([previous["options"], fresh]) != submitted_hash:
                raise Conflict("Коммерческие условия изменились. Повторите расчёт")
            for plan in fresh["plans"]:
                if any(line["comparison_total"] is None for line in plan["lines"]):
                    raise Conflict(
                        "Подтвердите соответствия, излишек упаковки и коммерческие условия"
                    )
                plan_id = uuid4()
                await conn.execute(
                    insert(plans).values(
                        id=plan_id,
                        session_id=ident,
                        supplier_id=UUID(plan["supplier_id"]),
                        calculation_revision=revision,
                        grouping_key=plan["grouping_key"],
                        status="confirmed",
                        idempotency_key=fingerprint([str(ident), revision, plan["grouping_key"]]),
                        snapshot={key: value for key, value in plan.items() if key != "lines"},
                    )
                )
                await conn.execute(
                    insert(plan_items),
                    [
                        {
                            "id": uuid4(),
                            "order_plan_id": plan_id,
                            "allocation_id": UUID(line["allocation_id"]),
                            "snapshot": line,
                        }
                        for line in plan["lines"]
                    ],
                )
            await conn.execute(
                update(sessions)
                .where(sessions.c.id == ident)
                .values(
                    status="confirmed",
                    updated_at=func.now(),
                )
            )
            await log(conn, "need_confirm", actor, "succeeded", object_id=ident)
            return {"id": ident, "plans": await self.order_plans(conn, ident)}

    async def order_plans(self, conn: AsyncConnection, ident: UUID) -> list[dict]:
        rows = [
            dict(row)
            for row in (
                await conn.execute(
                    select(plans)
                    .where(
                        plans.c.session_id == ident,
                    )
                    .order_by(plans.c.created_at, plans.c.id)
                )
            ).mappings()
        ]
        lines = defaultdict(list)
        for row in (
            await conn.execute(
                select(plan_items).where(
                    plan_items.c.order_plan_id.in_([row["id"] for row in rows]),
                )
            )
        ).mappings():
            lines[row["order_plan_id"]].append(
                {
                    "id": row["id"],
                    "external_order_line_id": row["external_order_line_id"],
                    **row["snapshot"],
                }
            )
        return [{**row, "lines": lines[row["id"]]} for row in rows]

    async def plans_for(self, ident: UUID) -> dict:
        async with self.engine.connect() as conn:
            session = await self.session(conn, ident)
            return {
                "id": ident,
                "external_need_id": session["external_need_id"],
                "external_revision": session["external_revision"],
                "plans": await self.order_plans(conn, ident),
            }

    async def acknowledge(self, ident: UUID, response: dict, actor: str) -> dict:
        async with self.engine.begin() as conn:
            await catalog_lock(conn, shared=True)
            session_id = await conn.scalar(select(plans.c.session_id).where(plans.c.id == ident))
            if session_id is None:
                raise NotFound("План не найден")
            await self.session(conn, session_id, lock=True)
            row = (
                (await conn.execute(select(plans).where(plans.c.id == ident).with_for_update()))
                .mappings()
                .one_or_none()
            )
            if row["idempotency_key"] != response["idempotency_key"]:
                raise Conflict("Ключ подтверждения не соответствует плану")
            if row["snapshot"]["missing_onec_fields"]:
                raise Conflict("В плане отсутствуют реквизиты для 1С")
            lines = dict(
                (
                    await conn.execute(
                        select(
                            plan_items.c.id,
                            plan_items.c.external_order_line_id,
                        ).where(plan_items.c.order_plan_id == ident)
                    )
                )
                .tuples()
                .all()
            )
            if set(response["lines"]) != set(lines) or len(set(response["lines"].values())) != len(
                lines
            ):
                raise Conflict(
                    "Подтверждение должно содержать уникальные идентификаторы всех строк"
                )
            if row["external_order_guid"]:
                if (
                    row["external_order_guid"] != response["external_order_guid"]
                    or lines != response["lines"]
                ):
                    raise Conflict("План уже подтверждён с другим документом или строками")
                return {"id": ident, "status": "acknowledged"}
            for line_id, external_id in response["lines"].items():
                await conn.execute(
                    update(plan_items)
                    .where(plan_items.c.id == line_id)
                    .values(external_order_line_id=external_id)
                )
            await conn.execute(
                update(plans)
                .where(plans.c.id == ident)
                .values(
                    status="acknowledged",
                    external_order_guid=response["external_order_guid"],
                )
            )
            incomplete = await conn.scalar(
                select(plans.c.id)
                .where(
                    plans.c.session_id == row["session_id"],
                    plans.c.status != "acknowledged",
                )
                .limit(1)
            )
            if not incomplete:
                await conn.execute(
                    update(sessions)
                    .where(sessions.c.id == row["session_id"])
                    .values(status="completed")
                )
            await log(conn, "onec_acknowledge", actor, "succeeded", object_id=ident)
            return {"id": ident, "status": "acknowledged"}

    async def confirm_mapping(self, data: dict, actor: str) -> dict:
        async with self.engine.begin() as conn:
            await catalog_lock(conn, shared=True)
            data = {**data, "product_id": await canonical_id(conn, data["product_id"])}
            ident = await conn.scalar(
                upsert(mappings)
                .values(
                    id=uuid4(),
                    confirmed_by=actor,
                    mapping_method="operator",
                    **{k: v for k, v in data.items() if k != "evidence"},
                    evidence={"description": data["evidence"]},
                )
                .on_conflict_do_nothing()
                .returning(mappings.c.id)
            )
            if ident is None:
                ident = await conn.scalar(
                    select(mappings.c.id).where(
                        mappings.c.product_id == data["product_id"],
                        mappings.c.onec_guid == data["onec_guid"],
                        mappings.c.onec_characteristic_guid.is_not_distinct_from(
                            data["onec_characteristic_guid"]
                        ),
                        mappings.c.revoked_at.is_(None),
                    )
                )
            await log(conn, "mapping_confirm", actor, "succeeded", object_id=ident)
            return {"id": ident}

    async def mapper_lines(self, session_id: UUID) -> list[dict]:
        async with self.engine.connect() as conn:
            await self.session(conn, session_id)
            result = await conn.execute(
                select(items)
                .where(items.c.session_id == session_id)
                .order_by(
                    items.c.external_line_id,
                )
            )
            return [dict(row) for row in result.mappings()]

    async def saved_mapper_job(self, session_id: UUID, key: str) -> UUID | None:
        async with self.engine.connect() as conn:
            return await conn.scalar(
                select(requests.c.result_id).where(
                    requests.c.scope == f"mapper:{session_id}",
                    requests.c.key == key,
                )
            )

    async def register_mapper_job(self, session_id: UUID, key: str, mapper_id: UUID) -> None:
        async with self.engine.begin() as conn:
            await catalog_lock(conn, shared=True)
            await conn.execute(
                upsert(requests)
                .values(
                    scope=f"mapper:{session_id}",
                    key=key,
                    request_hash=key,
                    result_id=mapper_id,
                )
                .on_conflict_do_nothing()
            )
            await log(conn, "mapper_submit", "integration", "succeeded", object_id=session_id)

    async def ensure_mapper_job(self, session_id: UUID, mapper_id: UUID) -> None:
        async with self.engine.connect() as conn:
            if not await conn.scalar(
                select(requests.c.result_id).where(
                    requests.c.scope == f"mapper:{session_id}",
                    requests.c.result_id == mapper_id,
                )
            ):
                raise NotFound("Задание Mapper не относится к потребности")
