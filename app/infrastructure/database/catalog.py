# app/infrastructure/database/catalog.py
"""Чтение каталога и управление поставщиками и источниками."""

from uuid import UUID, uuid4

from sqlalchemy import func, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncEngine

from app.infrastructure.database.jobs import NotFound, log
from app.infrastructure.database.schema import (
    agreements,
    jobs,
    manufacturers,
    mappings,
    observations,
    offers,
    operations,
    price_lists,
    products,
    sources,
    suppliers,
    versions,
)


def like(value: str) -> str:
    return "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class Catalog:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def supplier_list(self, query: str = "") -> list[dict]:
        counts = (
            select(func.count())
            .where(
                offers.c.supplier_id == suppliers.c.id,
                offers.c.is_available_in_source.is_(True),
            )
            .correlate(suppliers)
            .scalar_subquery()
        )
        terms = (
            select(func.count())
            .where(
                agreements.c.supplier_id == suppliers.c.id,
            )
            .correlate(suppliers)
            .scalar_subquery()
        )
        enabled = (
            select(sources.c.id)
            .where(
                sources.c.supplier_id == suppliers.c.id,
                sources.c.enabled.is_(True),
                sources.c.url.is_not(None),
            )
            .correlate(suppliers)
            .exists()
        )
        async with self.engine.connect() as conn:
            rows = (
                (
                    await conn.execute(
                        select(
                            suppliers,
                            counts.label("offer_count"),
                            terms.label("agreement_count"),
                            enabled.label("online"),
                        )
                        .where(
                            suppliers.c.archived_at.is_(None),
                            or_(
                                suppliers.c.name.ilike(like(query)),
                                suppliers.c.inn.ilike(like(query)),
                            ),
                        )
                        .order_by(suppliers.c.name)
                        .limit(200)
                    )
                )
                .mappings()
                .all()
            )
            same_file = func.row_number().over(
                partition_by=(sources.c.supplier_id, price_lists.c.path),
                order_by=(price_lists.c.accepted_at.desc(), price_lists.c.id),
            )
            files = (
                select(
                    price_lists.c.id,
                    price_lists.c.filename,
                    price_lists.c.price_date,
                    sources.c.supplier_id,
                    price_lists.c.accepted_at,
                    same_file.label("file_rank"),
                )
                .join(sources, sources.c.id == price_lists.c.source_id)
                .where(
                    price_lists.c.path.is_not(None),
                    sources.c.supplier_id.in_([r["id"] for r in rows]),
                )
                .subquery()
            )
            rank = func.row_number().over(
                partition_by=files.c.supplier_id,
                order_by=(files.c.accepted_at.desc(), files.c.id),
            )
            distinct_files = (
                select(files, rank.label("rank")).where(files.c.file_rank == 1).subquery()
            )
            snapshots = (
                (await conn.execute(select(distinct_files).where(distinct_files.c.rank <= 2)))
                .mappings()
                .all()
            )
            by_supplier = {}
            for row in sorted(snapshots, key=lambda r: r["rank"]):
                by_supplier.setdefault(row["supplier_id"], []).append(dict(row))
            return [{**r, "files": by_supplier.get(r["id"], [])} for r in rows]

    async def change_supplier(self, values: dict, actor: str, ident: UUID | None = None) -> dict:
        if ident is None:
            statement = insert(suppliers).values(id=uuid4(), **values)
        else:
            statement = (
                update(suppliers)
                .where(suppliers.c.id == ident)
                .values(
                    **values,
                    updated_at=func.now(),
                )
            )
        async with self.engine.begin() as conn:
            row = (await conn.execute(statement.returning(suppliers))).mappings().one_or_none()
            if row is None:
                raise NotFound("Поставщик не найден")
            await log(conn, "supplier_update", actor, "succeeded", supplier_id=row["id"])
        return dict(row)

    async def source_list(self, supplier_id: UUID | None = None) -> list[dict]:
        stmt = select(sources).order_by(sources.c.name)
        if supplier_id is not None:
            stmt = stmt.where(sources.c.supplier_id == supplier_id)
        return await self.rows(stmt.limit(300))

    async def change_source(
        self,
        values: dict,
        actor: str,
        *,
        supplier_id: UUID | None = None,
        ident: UUID | None = None,
    ) -> dict:
        if ident is None:
            statement = insert(sources).values(id=uuid4(), supplier_id=supplier_id, **values)
        else:
            statement = (
                update(sources)
                .where(sources.c.id == ident)
                .values(
                    **values,
                    updated_at=func.now(),
                    revision=sources.c.revision + 1,
                )
            )
        async with self.engine.begin() as conn:
            row = (await conn.execute(statement.returning(sources))).mappings().one_or_none()
            if row is None:
                raise NotFound("Источник не найден")
            await log(
                conn,
                "source_update",
                actor,
                "succeeded",
                source_id=row["id"],
                supplier_id=row["supplier_id"],
            )
        return dict(row)

    async def bootstrap(self, url: str) -> UUID:
        async with self.engine.begin() as conn:
            await conn.execute(
                upsert(suppliers)
                .values(
                    id=uuid4(),
                    slug="santech",
                    name="Сантехкомплект",
                    website_url="https://www.santech.ru/",
                )
                .on_conflict_do_nothing(index_elements=[suppliers.c.slug])
            )
            supplier = await conn.scalar(
                select(suppliers.c.id).where(suppliers.c.slug == "santech")
            )
            await conn.execute(
                upsert(sources)
                .values(
                    id=uuid4(),
                    supplier_id=supplier,
                    code="main",
                    name="Основной прайс",
                    adapter="santech",
                    kind="xlsx",
                    url=url,
                    enabled=True,
                    full_catalog=True,
                    config={
                        "allowed_hosts": ["www.santech.ru", "santech.ru"],
                        "min_catalog_ratio": "0.75",
                    },
                )
                .on_conflict_do_nothing(index_elements=[sources.c.supplier_id, sources.c.code])
            )
            return await conn.scalar(
                select(sources.c.id).where(
                    sources.c.supplier_id == supplier,
                    sources.c.code == "main",
                )
            )

    async def rows(self, statement) -> list[dict]:
        async with self.engine.connect() as conn:
            return [dict(row) for row in (await conn.execute(statement)).mappings()]

    async def totals(self) -> dict:
        async with self.engine.connect() as conn:
            return dict(
                (
                    await conn.execute(
                        select(
                            select(func.count())
                            .select_from(products)
                            .where(products.c.archived_at.is_(None))
                            .scalar_subquery()
                            .label("products"),
                            select(func.count())
                            .select_from(offers)
                            .where(offers.c.is_available_in_source.is_(True))
                            .scalar_subquery()
                            .label("offers"),
                            select(func.count())
                            .select_from(suppliers)
                            .where(suppliers.c.archived_at.is_(None))
                            .scalar_subquery()
                            .label("suppliers"),
                        )
                    )
                )
                .mappings()
                .one()
            )

    async def makers(self) -> list[dict]:
        return await self.rows(
            select(manufacturers.c.id, manufacturers.c.name)
            .order_by(manufacturers.c.name)
            .limit(300)
        )

    async def search(
        self,
        q: str,
        supplier: UUID | None,
        maker: UUID | None,
        source: UUID | None,
        page: int,
        size: int,
    ) -> dict:
        filters = [products.c.archived_at.is_(None)]
        offer_filters = [
            offers.c.product_id == products.c.id,
            offers.c.is_available_in_source.is_(True),
        ]
        if supplier:
            offer_filters.append(offers.c.supplier_id == supplier)
        if source:
            offer_filters.append(offers.c.source_id == source)
        if maker:
            filters.append(products.c.manufacturer_id == maker)
        if supplier or source:
            filters.append(select(offers.c.id).where(*offer_filters).exists())
        if q:
            term = like(q)
            identity_match = (
                select(offers.c.id)
                .where(
                    *offer_filters,
                    or_(
                        *[
                            offers.c[field].ilike(term)
                            for field in ("supplier_article", "ens_number", "jde_number", "sku")
                        ]
                    ),
                )
                .exists()
            )
            try:
                onec_guid = UUID(q)
            except ValueError:
                onec_guid = None
            filters.append(
                or_(
                    products.c.name.ilike(term),
                    products.c.mpn.ilike(term),
                    identity_match,
                    select(mappings.c.id)
                    .where(
                        mappings.c.product_id == products.c.id,
                        mappings.c.onec_guid == onec_guid,
                        mappings.c.revoked_at.is_(None),
                    )
                    .exists()
                    if onec_guid
                    else False,
                )
            )
        async with self.engine.connect() as conn:
            total = await conn.scalar(select(func.count()).select_from(products).where(*filters))
            rows = (
                (
                    await conn.execute(
                        select(
                            products.c.id,
                            products.c.name,
                            products.c.mpn,
                            products.c.unit,
                            manufacturers.c.name.label("manufacturer"),
                        )
                        .outerjoin(manufacturers, products.c.manufacturer_id == manufacturers.c.id)
                        .where(
                            *filters,
                        )
                        .order_by(products.c.name, products.c.id)
                        .offset((page - 1) * size)
                        .limit(size)
                    )
                )
                .mappings()
                .all()
            )
            if not rows:
                return {"items": [], "total": total, "page": page, "size": size}
            filtered = [
                offers.c.product_id.in_([r["id"] for r in rows]),
                offers.c.is_available_in_source.is_(True),
            ]
            if supplier:
                filtered.append(offers.c.supplier_id == supplier)
            if source:
                filtered.append(offers.c.source_id == source)
            grouped = {}
            matches = (
                await conn.execute(
                    select(
                        offers.c.product_id,
                        offers.c.supplier_id,
                        offers.c.supplier_article,
                        versions.c.price_status,
                        versions.c.price_with_vat,
                        versions.c.currency,
                        versions.c.price_unit,
                        versions.c.price_quantity,
                    )
                    .join(versions, offers.c.current_version_id == versions.c.id)
                    .where(*filtered)
                )
            ).mappings()
            for result in matches:
                grouped.setdefault(result["product_id"], []).append(result)
            return {
                "items": [
                    self.display_price(dict(row), grouped.get(row["id"], [])) for row in rows
                ],
                "total": total,
                "page": page,
                "size": size,
            }

    @staticmethod
    def display_price(product: dict, current: list) -> dict:
        bases = {
            (r["currency"], r["price_unit"], r["price_quantity"])
            for r in current
            if r["price_with_vat"] is not None and r["price_unit"] and r["currency"]
        }
        price, currency = None, None
        if len(bases) == 1 and all(r["price_with_vat"] is not None for r in current):
            currency, unit, quantity = next(iter(bases))
            if unit == product["unit"] and quantity == 1:
                price = min(r["price_with_vat"] for r in current)
        article = product["mpn"] or next(
            iter(sorted({r["supplier_article"] for r in current if r["supplier_article"]})), None
        )
        return {
            **product,
            "article": article,
            "supplier_count": len({r["supplier_id"] for r in current}),
            "price_from": price,
            "currency": currency,
            "on_request": any(r["price_status"] == "on_request" for r in current),
        }

    async def product(self, ident: UUID) -> dict:
        rows = await self.rows(select(products).where(products.c.id == ident))
        if not rows:
            raise NotFound("Товар не найден")
        return rows[0]

    async def product_offers(self, product_id: UUID) -> list[dict]:
        terms = versions.alias("terms")
        return await self.rows(
            select(
                offers,
                suppliers.c.name.label("supplier_name"),
                sources.c.name.label("source_name"),
                sources.c.last_checked_at,
                *[c.label(f"terms_{c.name}") for c in terms.c],
            )
            .join(suppliers, offers.c.supplier_id == suppliers.c.id)
            .join(sources, offers.c.source_id == sources.c.id)
            .join(terms, offers.c.current_version_id == terms.c.id)
            .where(offers.c.product_id == product_id)
            .order_by(suppliers.c.name)
        )

    async def history(self, offer_id: UUID) -> list[dict]:
        return await self.rows(
            select(versions)
            .where(
                versions.c.offer_id == offer_id,
            )
            .order_by(versions.c.created_at.desc())
            .limit(100)
        )

    async def snapshots(self, source_id: UUID | None) -> list[dict]:
        stmt = select(
            price_lists.c.id,
            price_lists.c.source_id,
            price_lists.c.filename,
            price_lists.c.price_date,
            price_lists.c.sha256,
            price_lists.c.created_at,
            price_lists.c.received_at,
            price_lists.c.accepted_at,
            price_lists.c.origin,
            price_lists.c.is_current,
            price_lists.c.source_url,
            price_lists.c.summary,
            price_lists.c.removed_at,
            price_lists.c.path.is_not(None).label("retained"),
        )
        if source_id:
            stmt = stmt.where(price_lists.c.source_id == source_id)
        return await self.rows(stmt.order_by(price_lists.c.accepted_at.desc()).limit(100))

    async def audit(self) -> dict:
        async with self.engine.connect() as conn:
            statuses = (
                (
                    await conn.execute(
                        select(
                            select(func.count())
                            .select_from(offers)
                            .scalar_subquery()
                            .label("offer_records"),
                            select(func.count())
                            .select_from(versions)
                            .scalar_subquery()
                            .label("offer_versions"),
                            select(func.count())
                            .select_from(observations)
                            .scalar_subquery()
                            .label("observations"),
                            select(func.count())
                            .select_from(price_lists)
                            .scalar_subquery()
                            .label("price_lists"),
                            select(func.count(func.distinct(price_lists.c.path)))
                            .select_from(price_lists)
                            .where(price_lists.c.path.is_not(None))
                            .scalar_subquery()
                            .label("retained_files"),
                        )
                    )
                )
                .mappings()
                .one()
            )
            duplicate_offers = (
                select(offers.c.source_id, offers.c.source_item_key)
                .group_by(
                    offers.c.source_id,
                    offers.c.source_item_key,
                )
                .having(func.count() > 1)
                .subquery()
            )
            duplicate_products = (
                select(products.c.identity_key)
                .group_by(products.c.identity_key)
                .having(func.count() > 1)
                .subquery()
            )
            duplicates = (
                (
                    await conn.execute(
                        select(
                            select(func.count())
                            .select_from(duplicate_offers)
                            .scalar_subquery()
                            .label("offers"),
                            select(func.count())
                            .select_from(duplicate_products)
                            .scalar_subquery()
                            .label("products"),
                        )
                    )
                )
                .mappings()
                .one()
            )
        return {"history": dict(statuses), "duplicate_keys": dict(duplicates)}

    async def filespec(self, ident: UUID) -> dict:
        rows = await self.rows(
            select(price_lists.c.path, price_lists.c.filename).where(
                price_lists.c.id == ident,
                price_lists.c.path.is_not(None),
            )
        )
        if not rows:
            raise NotFound("Файл прайса не хранится")
        return rows[0]

    async def job_list(self, limit: int = 25) -> list[dict]:
        return await self.rows(
            select(
                jobs.c.id,
                jobs.c.source_id,
                jobs.c.status,
                jobs.c.filename,
                jobs.c.error,
                jobs.c.progress,
                jobs.c.created_at,
                suppliers.c.name.label("supplier_name"),
            )
            .join(sources, jobs.c.source_id == sources.c.id)
            .join(suppliers, suppliers.c.id == sources.c.supplier_id)
            .order_by(jobs.c.created_at.desc())
            .limit(limit)
        )

    async def journal(self) -> list[dict]:
        return await self.rows(
            select(
                operations,
                sources.c.name.label("source_name"),
                suppliers.c.name.label("supplier_name"),
                jobs.c.started_at,
                jobs.c.finished_at,
            )
            .outerjoin(sources, sources.c.id == operations.c.source_id)
            .outerjoin(
                suppliers,
                suppliers.c.id == func.coalesce(operations.c.supplier_id, sources.c.supplier_id),
            )
            .outerjoin(jobs, jobs.c.id == operations.c.job_id)
            .order_by(operations.c.id.desc())
            .limit(200)
        )
