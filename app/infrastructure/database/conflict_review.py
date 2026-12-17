# app/infrastructure/database/conflict_review.py
"""Проверка одной сохранённой строки под той же блокировкой, что и публикация."""

from collections import Counter
from uuid import UUID, uuid4

from sqlalchemy import func, insert, null, select, update

from app.domain.product_identity import known
from app.infrastructure.database.characteristics import refresh_products
from app.infrastructure.database.imports import observed_quotes
from app.infrastructure.database.jobs import Conflict, log
from app.infrastructure.database.product_identity import Item, Plan, assign, catalog_lock
from app.infrastructure.database.schema import (
    jobs,
    observations,
    offers,
    price_lists,
    products,
    sources,
    suppliers,
)
from app.infrastructure.database.schema import (
    source_conflicts as reviews,
)


class ConflictReview:
    def __init__(self, store):
        self.engine = store.jobs.engine
        self.publisher = store.publisher

    async def page(self, source_id: UUID | None, code: str, page: int) -> dict:
        criteria = [reviews.c.decision.is_(None)]
        if source_id:
            criteria.append(reviews.c.source_id == source_id)
        if code:
            criteria.append(reviews.c.source_item_key == code)
        async with self.engine.connect() as conn:
            count = await conn.scalar(select(func.count()).select_from(reviews).where(*criteria))
            rows = (
                (
                    await conn.execute(
                        select(
                            reviews,
                            suppliers.c.name.label("supplier"),
                            sources.c.name.label("series"),
                            price_lists.c.price_date,
                        )
                        .join(sources, reviews.c.source_id == sources.c.id)
                        .join(suppliers, sources.c.supplier_id == suppliers.c.id)
                        .join(price_lists, reviews.c.price_list_id == price_lists.c.id)
                        .where(*criteria)
                        .order_by(reviews.c.created_at, reviews.c.id)
                        .limit(20)
                        .offset(20 * (page - 1))
                    )
                )
                .mappings()
                .all()
            )
        return dict(conflicts=rows, count=count, page_number=page, more=count > page * 20)

    async def decide(
        self, ident: UUID, revision: UUID, decision: str, selected: int | None, actor: str
    ) -> dict:
        async with self.engine.begin() as conn:
            await catalog_lock(conn)
            item = (
                (
                    await conn.execute(
                        select(reviews)
                        .where(
                            reviews.c.id == ident,
                            reviews.c.revision == revision,
                            reviews.c.decision.is_(None),
                        )
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if not item:
                raise Conflict("Решение или данные изменились. Обновите список")
            source = (
                (
                    await conn.execute(
                        select(sources).where(sources.c.id == item["source_id"]).with_for_update()
                    )
                )
                .mappings()
                .one()
            )
            price = (
                (
                    await conn.execute(
                        select(price_lists).where(price_lists.c.id == item["price_list_id"])
                    )
                )
                .mappings()
                .one()
            )
            active = await conn.scalar(
                select(jobs.c.id)
                .where(jobs.c.source_id == source["id"], jobs.c.status.in_(("queued", "running")))
                .limit(1)
            )
            if (
                active
                or not price["is_current"]
                or source["revision"] != item["evidence"]["source_revision"]
            ):
                raise Conflict("Источник обновляется или версия устарела. Сверьте актуальный прайс")
            result = None
            if decision == "defer":
                await conn.execute(
                    update(reviews).where(reviews.c.id == ident).values(revision=uuid4())
                )
            else:
                rows = item["evidence"]["rows"]
                if selected is None or not 0 <= selected < len(rows):
                    raise Conflict("Укажите подтверждённую строку прайса")
                row = rows[selected]
                if row["values"].get("is_available_in_source") is False:
                    raise Conflict("Строка не содержит действующего предложения")
                result = await self.apply(conn, source, item, row, decision)
                await conn.execute(
                    update(reviews)
                    .where(reviews.c.id == ident)
                    .values(
                        decision=decision,
                        selected_row=selected,
                        result_offer_id=result,
                        actor=actor,
                        decided_at=func.clock_timestamp(),
                    )
                )
                remaining = await conn.scalar(
                    select(func.count())
                    .select_from(reviews)
                    .where(reviews.c.price_list_id == price["id"], reviews.c.decision.is_(None))
                )
                summary = dict(
                    price["summary"],
                    pending_conflicts=remaining,
                    published_codes=price["summary"]["unique_codes"] - remaining,
                )
                await conn.execute(
                    update(price_lists)
                    .where(price_lists.c.id == price["id"])
                    .values(summary=summary)
                )
                await conn.execute(
                    update(jobs).where(jobs.c.id == price["job_id"]).values(progress=summary)
                )
            await log(
                conn,
                "source_conflict",
                actor,
                "succeeded",
                source_id=source["id"],
                supplier_id=source["supplier_id"],
                job_id=price["job_id"],
                object_id=ident,
                details=dict(
                    decision=decision,
                    selected_row=selected,
                    revision=str(revision),
                    price_list_id=str(price["id"]),
                    fingerprint=item["fingerprint"],
                    code=item["source_item_key"],
                    offer_id=str(result) if result else None,
                ),
            )
            return {"decision": decision, "offer_id": result}

    async def apply(self, conn, source, item, row, decision):
        key = item["source_item_key"]
        current = (
            (
                await conn.execute(
                    select(offers)
                    .where(offers.c.source_id == source["id"], offers.c.source_item_key == key)
                    .with_for_update()
                )
            )
            .mappings()
            .one_or_none()
        )
        if (
            current
            and (
                current["id"] != item["offer_id"]
                or current["product_id"] != item["product_id"]
                or current["current_version_id"] != item["version_id"]
                or current["is_available_in_source"]
            )
        ) or (not current and (item["offer_id"] or decision == "same")):
            raise Conflict("Прежняя привязка изменилась или отсутствует")
        pair = (source["id"], key)
        facts = known(row["values"])
        quotes = {}
        plan = Plan()
        if decision == "different":
            if current:
                # UNIQUE сохраняется. Исходный код и обе стороны привязки остаются в журнале и наблюдениях.
                await conn.execute(
                    update(offers)
                    .where(offers.c.id == current["id"])
                    .values(
                        source_item_key="retired:" + str(current["id"]),
                        updated_at=func.clock_timestamp(),
                    )
                )
            assign((pair,), (), {pair: Item(None, None, source["supplier_id"], facts)}, {}, plan)
            await self.publisher.identity.apply(conn, plan, {}, "review")
        elif decision == "same":
            pid = current["product_id"]
            plan.targets[pair] = pid
            if source["kind"] == "openapi":
                quotes = {
                    r.offer_id: r
                    for r in await conn.execute(observed_quotes(source["id"], [current["id"]]))
                }
            await conn.execute(
                update(offers)
                .where(offers.c.id == current["id"])
                .values(characteristic_extraction=null())
            )
            # Общую карточку не перезаписываем по названию одного из продавцов.
            others = await conn.scalar(
                select(offers.c.id)
                .where(offers.c.product_id == pid, offers.c.id != current["id"])
                .limit(1)
            )
            if not others:
                attrs = (
                    await conn.scalar(select(products.c.attributes).where(products.c.id == pid))
                ).copy()
                attrs.update(
                    {
                        k: v
                        for k, v in facts.items()
                        if k not in ("name", "mpn", "manufacturer", "article", "unit")
                    }
                )
                await conn.execute(
                    update(products)
                    .where(products.c.id == pid)
                    .values(name=facts["name"], attributes=attrs, updated_at=func.clock_timestamp())
                )
        else:
            raise Conflict("Неизвестное решение")
        links = {}

        await self.publisher.apply_batch(
            conn, source, [row], links, Counter(), plan.targets, None, quotes
        )
        offer_id, version_id = links[key]
        payload = {
            **row["raw"],
            "_identity": facts,
            "_groups": row["values"].get("category_path", []),
        }
        if row.get("pricing"):
            payload["_pricing"] = row["pricing"]
        await conn.execute(
            insert(observations).values(
                source_id=source["id"],
                price_list_id=item["price_list_id"],
                offer_id=offer_id,
                offer_version_id=version_id,
                sheet_name=row["sheet"],
                row_number=row["row"],
                source_item_key=key,
                original_payload=payload,
                is_primary=True,
            )
        )
        await refresh_products(conn, [plan.targets[pair]])
        return offer_id
