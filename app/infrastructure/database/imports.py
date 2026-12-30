# app/infrastructure/database/imports.py
"""Пакетная публикация снимка и неизменяемая история цен."""

from collections import Counter
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from itertools import batched
from time import perf_counter
from typing import NamedTuple
from uuid import UUID, uuid4

from sqlalchemy import func, insert, null, select, text, update
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.application.vi_openapi import MOSCOW, quote_values
from app.application.vi_products import same_listing
from app.domain.adl_offers import commercial_key as adl_key
from app.domain.adl_offers import evaluated as adl_evaluated
from app.domain.catalog import fingerprint, normalized
from app.domain.completeness import issues
from app.domain.product_identity import known
from app.domain.xlsx_profile import RASHWORK_PROFILES
from app.infrastructure.database.characteristics import (
    refresh_file_changes,
    refresh_products,
    skip_retag,
)
from app.infrastructure.database.enrichment_jobs import (
    enqueue_selective,
    invalidate_changed,
)
from app.infrastructure.database.jobs import log
from app.infrastructure.database.product_identity import Plan, ProductIdentityRepository
from app.infrastructure.database.rashwork_offers import reconcile
from app.infrastructure.database.rosma_matching import resolve_santech_articles
from app.infrastructure.database.schema import (
    observations,
    offers,
    price_lists,
    versions,
)
from app.infrastructure.database.source_conflicts import item_key as item_key
from app.infrastructure.database.source_conflicts import prepare, supersede
from app.infrastructure.database.valtec import edition as valtec_edition
from app.infrastructure.database.valtec import successors

_COMMERCIAL = (
    "currency",
    "price_unit",
    "price_quantity",
    "pack_quantity",
    "minimum_order_quantity",
    "order_increment",
    "available_quantity",
    "discount_included",
    "payment_terms",
    "delivery_terms",
    "lead_time_days",
    "organization_guid",
    "project_code",
    "contract_guid",
    "valid_from",
    "valid_until",
    "vat_rate",
)
_DECIMALS = {
    "wholesale_price",
    "retail_price",
    "price_without_vat",
    "price_with_vat",
    "listed_price",
    "price_quantity",
    "pack_quantity",
    "minimum_order_quantity",
    "order_increment",
    "available_quantity",
    "vat_rate",
}


_PRICES = ("listed_price", "price_with_vat", "price_without_vat", "retail_price", "wholesale_price")
_DESCRIPTION = (
    "original_name",
    "supplier_article",
    "original_brand",
    "original_manufacturer",
    "mpn_raw",
    "is_available_in_source",
)


def price_record(values: dict, source_type: str) -> dict:
    data = {name: values.get(name) for name in _COMMERCIAL}
    data["price_unit"] = data["price_unit"] or values.get("unit")
    if (
        data["price_quantity"] is None
        and values.get("unit")
        and normalized(data["price_unit"]) == normalized(values["unit"])
    ):
        data["price_quantity"] = 1
    data.update(
        {
            name: values.get(name)
            for name in (
                "listed_price",
                "price_without_vat",
                "price_with_vat",
                "wholesale_price",
                "retail_price",
            )
        }
    )
    try:
        for field in _DECIMALS:
            if data[field] is not None:
                number = Decimal(str(data[field]))
                if (
                    not number.is_finite()
                    or number < 0
                    or number >= 10**16
                    or number.normalize().as_tuple().exponent < -8
                ):
                    raise InvalidOperation
                data[field] = number
    except InvalidOperation as error:
        raise SourceFormatError("Некорректные денежные или количественные условия") from error
    flags = set(values["price_flags"].values())
    data["price_status"] = next(
        status
        for status in (
            "invalid",
            "numeric",
            "on_request",
            "missing",
        )
        if status in flags
    )
    data["vat_mode"] = values.get("vat_mode") or (
        "included"
        if data["price_with_vat"] is not None
        else "excluded"
        if data["price_without_vat"] is not None
        else "unknown"
    )
    if data["listed_price"] is not None:
        dest = {"included": "price_with_vat", "excluded": "price_without_vat"}.get(data["vat_mode"])
        if dest and data[dest] is None:
            data[dest] = data["listed_price"]
    data["source_type"] = source_type
    return data


def commercial_hash(commercial: dict, extra: dict | None = None) -> str:
    """Пустые новые тарифы сохраняют прежний отпечаток обычного прайса."""
    if (terms := commercial.get("source_terms") or {}).get("adl"):
        return adl_key(terms)
    if terms.get("metallservis"):
        # Условия определяет набор цен, а не место ячейки или время пересборки XLS.
        fields = ("unit", "prices", "threshold_t", "defective", "check_size")
        commercial = dict(commercial, source_terms={k: terms[k] for k in fields})
    return fingerprint(
        {
            **{
                k: v
                for k, v in commercial.items()
                if v is not None or k not in {"retail_price", "wholesale_price"}
            },
            **(extra or {}),
        }
    )


def quote_terms(commercial: dict, product: dict, sku: str, region: str) -> dict:
    commercial.update(quote_values(product, sku))
    commercial["price_status"] = "numeric"
    dates = product.get("deliveryDates") or {}
    if not isinstance(dates, dict):
        raise SourceFormatError("Некорректные сроки поставки products", 200)
    return {
        "quote_region_id": region,
        "delivery_dates": {k: str(v)[:10] for k, v in dates.items() if v},
    }


def observed_quotes(source_id, keys=None):
    """Последние подтверждённые ответы products, включая прежние наблюдения внутри XLSX/ZIP-серии."""
    raw = observations.c.original_payload
    prior = observations.alias("last_file")
    last_params = (
        select(prior.c.original_payload["param"])
        .where(
            prior.c.offer_id == observations.c.offer_id,
            prior.c.source_id == source_id,
            prior.c.price_list_id.is_not(None),
            prior.c.is_primary,
        )
        .order_by(prior.c.id.desc())
        .limit(1)
        .correlate(observations)
        .scalar_subquery()
    )
    query = (
        select(
            last_params.label("params"),
            offers.c.vi_state.is_not(None).label("supplement"),
            versions.c.pack_quantity,
            versions.c.price_unit,
            versions.c.price_quantity,
            versions.c.currency,
            observations.c.offer_id,
            observations.c.source_item_key,
            observations.c.observed_at,
            raw["products"].label("product"),
            raw["quote_region_id"].astext.label("region"),
        )
        .select_from(
            observations.join(offers, offers.c.id == observations.c.offer_id).join(
                versions, versions.c.id == offers.c.current_version_id
            )
        )
        .where(
            observations.c.id >= offers.c.identity_from_item,
            observations.c.source_id == source_id,
            offers.c.vi_state.is_(None)
            | (
                offers.c.is_available_in_source
                & offers.c.vi_state["unconfirmed"].astext.is_distinct_from("true")
            ),
            observations.c.is_primary,
            raw.has_key("products"),
        )
    )
    if keys is not None:
        query = query.where(observations.c.offer_id.in_(keys))
    return query.distinct(observations.c.offer_id).order_by(
        observations.c.offer_id, observations.c.observed_at.desc(), observations.c.id.desc()
    )


def verify_snapshot(
    parsed: SourcePriceList,
    source: dict,
    previous: dict | None,
    retained: dict[str, int],
) -> None:
    if parsed.counts.get("errors"):
        first = parsed.issues[0] if parsed.issues else {}
        raise SourceFormatError(
            f"Строка {first.get('row', '?')}: {first.get('reason', 'ошибка структуры прайса')}"
        )
    if not previous:
        return
    if parsed.price_date and previous["price_date"] and parsed.price_date < previous["price_date"]:
        raise SourceFormatError("Дата прайса раньше действующей версии")
    if not source["full_catalog"] and source["kind"] != "openapi":
        return
    reasons = issues(parsed.counts, previous["summary"], source["config"], retained)
    if reasons:
        raise SourceFormatError(". ".join(reasons))


class SavedVersion(NamedTuple):
    offer_id: UUID
    version_id: UUID | None
    value_hash: str | None
    prices: tuple
    description: int


def listing_time(row: dict) -> datetime:
    """Дата подтверждения товара на странице, включая возобновлённые обходы."""
    try:
        moment = datetime.fromisoformat(row["raw"]["observed_at"])
    except (KeyError, ValueError, TypeError) as error:
        raise SourceFormatError("Неизвестно время наблюдения товара в каталоге") from error
    if moment.utcoffset() is None:
        raise SourceFormatError("Время наблюдения товара в каталоге без часового пояса")
    return moment


class Publisher:
    def __init__(
        self,
        batch_size: int,
        identity: ProductIdentityRepository,
    ) -> None:
        self.identity = identity
        self.batch_size = batch_size

    async def publish(
        self,
        conn: AsyncConnection,
        source: dict,
        parsed: SourcePriceList,
        price_id: UUID,
        previous_id: UUID | None = None,
    ) -> dict:
        if source["config"].get("parser") in {"newinex_xlsx", "kipa_xlsx"}:
            with skip_retag():
                return await self.publish_rows(conn, source, parsed, price_id, previous_id)
        if not source["config"].get("listing"):
            return await self.publish_rows(conn, source, parsed, price_id, previous_id)
        # Снимок уже сгруппирован по коду. Не загружаем его целиком в план идентификации.
        counts = Counter()
        for batch in batched(parsed.rows, self.batch_size):
            part = replace(parsed, rows=batch, counts={})
            counts.update(await self.publish_rows(conn, source, part, price_id, previous_id))
        counts["supplier_products"] = await conn.scalar(
            select(func.count(func.distinct(offers.c.product_id))).where(
                offers.c.supplier_id == source["supplier_id"], offers.c.is_available_in_source
            )
        )
        # Триггеры обновляют одну запись на карточку. Считаем только записи этой
        # публикации до COMMIT, пока их не может забрать обработчик индекса.
        counts["index_changes"] = await conn.scalar(
            text(
                "SELECT count(*) FROM product_index_changes WHERE xmin = pg_current_xact_id()::xid"
            )
        )
        return {**parsed.counts, **counts, "price_region": source["config"]["price_region"]}

    async def listing_plan(self, conn, source, incoming, rows, price_id):
        """Для уже известного описания сохраняем привязку без нового сопоставления."""
        prior = {
            r.source_item_key: r
            for r in await conn.execute(
                text("""
            SELECT o.source_item_key,o.product_id,o.is_available_in_source,
                   old.payload->'_identity' AS facts,old.payload->'param' AS params
            FROM supplier_offers o LEFT JOIN LATERAL (
                SELECT i.original_payload AS payload FROM price_list_items i
                WHERE i.offer_id=o.id AND i.source_id=o.source_id AND i.is_primary AND i.price_list_id IS NOT NULL
                ORDER BY i.id DESC LIMIT 1
            ) old ON true WHERE o.source_id=:source AND o.source_item_key=ANY(CAST(:keys AS text[]))
        """),
                dict(source=source["id"], keys=[key[1] for key, _, _ in incoming]),
            )
        }
        data = {item_key(r): r for r in rows}
        pending = []
        related = set()
        conflicts = {}
        for key, facts, context in incoming:
            previous = prior.get(key[1])
            row = data[key[1]]
            if previous:
                row["parameters_changed"] = previous.params != row["raw"].get("param")
            if differences := row["raw"].get("price_conflicts"):
                conflicts[key[1]] = {
                    "observations": differences,
                    "decision": "Принята цена с единицей последнего наблюдения",
                    "selected": row["values"].get("retail_price"),
                    "unit": row["values"].get("price_unit"),
                    "quantity": row["values"].get("price_quantity"),
                    "category_url": row["raw"]["category_url"],
                    "page": row["raw"]["page"],
                    "observed_at": row["raw"]["observed_at"],
                }
            if previous is None or previous.facts != facts:
                pending.append((key, facts, context))
            else:
                context["_identity"] = facts
                available = row["values"].get("is_available_in_source", True)
                if row["parameters_changed"] or previous.is_available_in_source != available:
                    related.add(previous.product_id)
        if conflicts:
            await log(
                conn,
                "listing_discrepancy",
                "import",
                "succeeded",
                source_id=source["id"],
                details={"price_list_id": str(price_id), "amounts": conflicts},
            )
        plan, old = await self.identity.plan(conn, pending, source) if pending else (Plan(), {})
        for code, prior_row in prior.items():
            plan.targets.setdefault((source["id"], code), prior_row.product_id)
        plan.affected.update(related)
        plan.affected.update(plan.targets[key] for key, _, _ in pending)
        return plan, old

    async def publish_rows(self, conn, source, parsed, price_id, previous_id):
        listing = source["config"].get("listing")
        links: dict[str, tuple[UUID, UUID]] = {}
        totals = {
            "new_products": 0,
            "changed_items": 0,
            "price_changes": 0,
            "disabled_items": 0,
            "updated_offers": 0,
            "new_offers": 0,
            "new_versions": 0,
            "changed_prices": 0,
            "unchanged_prices": 0,
        }
        historical = {}
        recovery = source.get("recovery", False)
        if not recovery and source["config"].get("parser") in RASHWORK_PROFILES:
            historical, promoted = await reconcile(conn, source, parsed.rows)
            totals["matched_series_offers"] = promoted + len(historical)
        if source.get("adapter") == "santech":
            await resolve_santech_articles(conn, parsed.rows)
        public = await valtec_edition(conn, source, parsed, price_id) if not recovery else None
        incoming, rows = await prepare(conn, source, parsed.rows, historical, price_id)
        identity_start = perf_counter()
        if listing:
            plan, old = await self.listing_plan(conn, source, incoming, rows, price_id)
        else:
            plan, old = await self.identity.plan(conn, incoming, source)
        facts = {key[1]: context["_identity"] for key, _, context in incoming}
        if source["config"].get("parser") in {"newinex_xlsx", "kipa_xlsx"}:
            if plan.previous or plan.redirects or plan.moves:
                raise SourceFormatError("Запрещено перемещение прежних предложений этой серии")
            # В ранних выпусках часть предложений обрабатывалась моделью.
            # Пересобираем их факты даже при неизменных параметрах книги.
            plan.affected.update(
                await conn.scalars(
                    update(offers)
                    .where(
                        offers.c.source_id == source["id"],
                        offers.c.characteristic_extraction.is_not(None),
                    )
                    .values(characteristic_extraction=null())
                    .returning(offers.c.product_id)
                )
            )
        if source.get("adapter") == "ridan":
            from app.infrastructure.database.schema import ridan_documents

            if plan.previous or plan.redirects:
                raise SourceFormatError("Ридан · запрещено перемещение прежних предложений")
            totals["ridan_reasons"] = dict(
                Counter(f.get("_ridan_reason", "new") for f in facts.values())
            )
            await conn.execute(
                insert(ridan_documents),
                [
                    dict(price_list_id=price_id, series=data["series"], evidence=data["evidence"])
                    for data in parsed.groups
                ],
            )
        if source.get("adapter") == "metallservis" and (
            plan.previous or plan.redirects or plan.moves
        ):
            raise SourceFormatError("МЕТАЛЛСЕРВИС · запрещено перемещение прежних предложений")
        if source.get("adapter") == "cnp":
            if plan.previous or plan.redirects:
                raise SourceFormatError("CNP · запрещено перемещение прежних предложений")
            totals["cnp_reasons"] = dict(
                Counter(f["_cnp_reason"] for f in facts.values() if f.get("_cnp_reason"))
            )
        if source.get("adapter") == "ldrf":
            totals["ldrf_reasons"] = dict(
                Counter(f["_ldrf_reason"] for f in facts.values() if f.get("_ldrf_reason"))
            )
            if plan.previous or plan.redirects:
                raise SourceFormatError("ЛД · запрещено перемещение прежних предложений")
        total = len(facts) + len(historical)
        totals.update(
            unique_codes=total,
            conflicts=0,
            pending_conflicts=0,
            published_codes=total,
            duplicate_selections=len(rows.selected),
            reassigned_offers=len(plan.previous),
        )
        reset = {key[1] for key in plan.changed}
        old_bindings = plan.previous
        affected = plan.affected
        await self.identity.apply(conn, plan, old, "import")
        totals["identity_seconds"] = round(perf_counter() - identity_start, 3)
        new_cards = plan.cards.keys() - old.keys()
        totals["new_products"] = len(new_cards)
        totals["merged_products"] = len(plan.redirects)
        targets = plan.targets
        del incoming, plan, old
        saved = None
        quotes = {}
        if source["kind"] == "openapi":
            saved = await self.saved_versions(conn, source["id"], list(facts) if recovery else None)
            ids = [r.offer_id for r in saved.values()] if recovery else None
            quotes = {r.offer_id: r for r in await conn.execute(observed_quotes(source["id"], ids))}
        for batch in batched(
            (r for r in rows if r["primary"] and item_key(r) not in historical), self.batch_size
        ):
            await self.apply_batch(
                conn, source, batch, links, totals, targets, saved, quotes, reset
            )
        if historical:
            for row in rows:
                key = item_key(row)
                if key not in historical:
                    continue
                facts[key] = known(row["values"])
                commercial = price_record(row["values"], "price_list")
                commercial["source_terms"] = row["raw"]["source_terms"]
                digest = commercial_hash(commercial)
                ident = historical[key]
                previous = await conn.scalar(
                    select(versions.c.id)
                    .where(versions.c.offer_id == ident, versions.c.value_hash == digest)
                    .limit(1)
                )
                version = previous or uuid4()
                if previous is None:
                    await conn.execute(
                        insert(versions).values(
                            id=version, offer_id=ident, value_hash=digest, **commercial
                        )
                    )
                    totals["new_versions"] += 1
                links[key] = ident, version
        if recovery:
            affected.update(targets[source["id"], key] for key in links)
        del saved, targets
        for batch in batched(rows, self.batch_size):
            await conn.execute(
                insert(observations),
                [
                    {
                        "source_id": source["id"],
                        "price_list_id": price_id,
                        "offer_id": links[item_key(row)][0],
                        "offer_version_id": links[item_key(row)][1],
                        **({"observed_at": listing_time(row)} if listing else {}),
                        "sheet_name": row["sheet"],
                        "row_number": row["row"],
                        "source_item_key": item_key(row),
                        "original_payload": {
                            **row["raw"],
                            **(
                                {"_previous_product_id": str(old_bindings[links[item_key(row)][0]])}
                                if links[item_key(row)][0] in old_bindings
                                else {}
                            ),
                            **(
                                {"_available": False}
                                if row["values"].get("is_available_in_source") is False
                                else {}
                            ),
                            **({"_identity": facts[item_key(row)]} if row["primary"] else {}),
                            "_groups": row["values"].get("category_path", []),
                            **(
                                {"_group_codes": row["group_codes"]} if "group_codes" in row else {}
                            ),
                            **({"_pricing": row["pricing"]} if "pricing" in row else {}),
                        },
                        "is_primary": row["primary"],
                    }
                    for row in batch
                ],
            )
        for batch in batched(reset, self.batch_size):
            affected.update(
                await conn.scalars(
                    text("""
                UPDATE supplier_offers o SET identity_from_item=i.id,
                    characteristic_extraction=CASE WHEN :clear THEN NULL ELSE o.characteristic_extraction END
                FROM price_list_items i WHERE i.price_list_id=:price_id AND i.is_primary AND i.offer_id=o.id
                    AND o.id=ANY(CAST(:ids AS uuid[])) RETURNING o.product_id
            """),
                    {
                        "price_id": price_id,
                        "ids": [links[k][0] for k in batch],
                        "clear": recovery,
                    },
                )
            )
        if not recovery and not listing:
            if source["full_catalog"] or source["kind"] == "openapi":
                totals["disabled_items"] = await self.disable_missing(
                    conn, source["id"], links, vi=source["kind"] == "openapi"
                )
                if source.get("adapter") == "ldrf":
                    missing = await conn.execute(
                        update(offers)
                        .where(
                            offers.c.source_id == source["id"],
                            offers.c.source_item_key.not_in(
                                select(observations.c.source_item_key).where(
                                    observations.c.price_list_id == price_id
                                )
                            ),
                        )
                        .values(
                            source_details={"ldrf": True, "absence_reason": "absent_from_snapshot"}
                        )
                    )
                    totals["absent_from_snapshot"] = missing.rowcount
            if public:
                affected.update(await successors(conn, source["id"], price_id, previous_id))
            await supersede(conn, source, links)
            await refresh_file_changes(conn, price_id, previous_id)
        if affected:
            await refresh_products(conn, affected)
        totals["unchanged_items"] = totals["updated_offers"] - totals["changed_items"]
        if not recovery:
            if source.get("adapter") == "ridan":
                await conn.execute(
                    update(offers)
                    .where(
                        offers.c.source_id == source["id"],
                        offers.c.source_details["ridan_residual"].astext.is_(None),
                        offers.c.characteristic_extraction.is_not(None),
                    )
                    .values(characteristic_extraction=None)
                )
            await invalidate_changed(conn, source["id"])
            await enqueue_selective(conn, price_id, previous_id)
        if recovery:
            return {**totals, "links": links, "selected": rows.selected}
        if listing:
            return totals
        totals["supplier_products"] = await conn.scalar(
            select(
                func.count(
                    func.distinct(offers.c.product_id),
                )
            ).where(
                offers.c.supplier_id == source["supplier_id"],
                offers.c.is_available_in_source.is_(True),
            )
        )
        return {**parsed.counts, **totals}

    async def disable_missing(
        self, conn: AsyncConnection, source_id: UUID, links: dict, *, vi=False
    ) -> int:
        """Новая версия ещё не видна статистике PostgreSQL. Сверяем уже построенный набор ключей."""
        active = select(offers.c.id, offers.c.source_item_key).where(
            offers.c.source_id == source_id, offers.c.is_available_in_source.is_(True)
        )
        if vi:
            # Подтверждённое дополнение не принадлежало предыдущему XML.
            active = active.where(offers.c.vi_state.is_(None))
        missing = []
        async with conn.stream(active.execution_options(yield_per=8192)) as stream:
            async for ident, key in stream:
                if key not in links or links[key][0] != ident:
                    missing.append(ident)
        count = 0
        for batch in batched(missing, self.batch_size):
            result = await conn.execute(
                update(offers)
                .where(
                    offers.c.source_id == source_id,
                    offers.c.id.in_(batch),
                    offers.c.is_available_in_source.is_(True),
                )
                .values(
                    is_available_in_source=False,
                    updated_at=func.now(),
                    **(
                        {
                            "vi_state": {
                                "status": "pending",
                                "check_required": True,
                                "effective_quantity": "0",
                                "source": "xml",
                            },
                        }
                        if vi
                        else {}
                    ),
                )
            )
            count += result.rowcount
        return count

    @staticmethod
    async def saved_versions(
        conn: AsyncConnection, source_id: UUID, keys: list[str] | None = None
    ) -> dict[str, SavedVersion]:
        """Читает прежние версии серии до записи первого пакета большого каталога."""
        query = (
            select(
                offers.c.source_item_key,
                offers.c.id,
                offers.c.current_version_id,
                versions.c.value_hash,
                *(versions.c[k] for k in _PRICES),
                *(offers.c[k] for k in _DESCRIPTION),
            )
            .outerjoin(versions, offers.c.current_version_id == versions.c.id)
            .where(offers.c.source_id == source_id)
        )
        if keys is not None:
            query = query.where(offers.c.source_item_key.in_(keys))
        async with conn.stream(query.execution_options(yield_per=4096)) as stream:
            return {
                row[0]: SavedVersion(row[1], row[2], row[3], tuple(row[4:9]), hash(tuple(row[9:])))
                async for row in stream
            }

    async def apply_batch(
        self,
        conn: AsyncConnection,
        source: dict,
        rows: list[dict],
        links: dict[str, tuple[UUID, UUID]],
        totals: dict,
        targets: dict,
        current: dict[str, SavedVersion] | None,
        quotes: dict,
        reset: set[str],
    ) -> None:
        if current is None:
            current = await self.saved_versions(conn, source["id"], [item_key(row) for row in rows])
        listing = source["config"].get("listing")
        new_offers, new_versions, updates = [], [], []
        for row in rows:
            val = row["values"]
            key = item_key(row)
            old = current.get(key)
            ident = old.offer_id if old else uuid4()
            product_id = targets[source["id"], key]
            offer_values = {
                "id": ident,
                "source_id": source["id"],
                "supplier_id": source["supplier_id"],
                "source_item_key": key,
                "product_id": product_id,
                "supplier_article": val.get("article"),
                "mpn_raw": val.get("mpn"),
                "sku": val.get("sku"),
                "ens_number": val.get("ens_number"),
                "jde_number": val.get("jde_number"),
                "original_name": (row["raw"].get("name") or val["name"])
                if val.get("is_available_in_source") is False
                else val["name"],
                "original_manufacturer": val.get("manufacturer"),
                "original_brand": val.get("brand"),
                "source_group_path": " / ".join(val.get("category_path", [])) or None,
                "product_url": val.get("info_url"),
            }
            if source.get("adapter") == "ridan":
                offer_values["source_details"] = {"ridan_residual": row["raw"]["residual"]}
            if row.get("source_details") or source["config"].get("parser") == "gazovik_xlsx":
                offer_values["source_details"] = row.get("source_details")
            if source.get("adapter") == "ldrf":
                available = val["is_available_in_source"]
                offer_values["is_available_in_source"] = available
                offer_values["source_details"] = {
                    "ldrf": True,
                    "absence_reason": None
                    if available
                    else "empty_stocks"
                    if not row["raw"]["warehouseStocks"]
                    else "zero_stocks",
                }
            supplement = row.get("vi_state")
            if source["kind"] == "openapi":
                offer_values.update(vi_state=supplement)
            if listing:
                offer_values["last_seen_at"] = listing_time(row)
            if not old:
                new_offers.append(offer_values)
                # При первом приёме обе цены сохраняются в той же транзакции.
                # Новая акция никогда не становится видимой до приёмки всей группы.
                conditions = row["raw"].get("source_terms") or {}
                if (
                    conditions.get("adl")
                    and conditions["base"]
                    and (conditions.get("chosen") or {}).get("page")
                ):
                    original, amount, status = adl_evaluated(
                        {**conditions, "promos": []},
                        conditions.get("rate"),
                        date.fromisoformat(row["raw"]["valuation_day"]),
                    )
                    prior = price_record(
                        dict(
                            val,
                            retail_price=amount,
                            price_without_vat=amount,
                            price_flags={"retail_price": status},
                        ),
                        "price_list",
                    )
                    prior["source_terms"] = original
                    new_versions.append(
                        dict(
                            id=uuid4(),
                            offer_id=ident,
                            value_hash=commercial_hash(prior),
                            created_at=datetime.now(UTC) - timedelta(microseconds=1),
                            **prior,
                        )
                    )
            # Опубликованный JSONL — локальный прайс. Тип web направляет утверждение
            # спецификации на повторную проверку интернет-страницы продавца.
            direct_web = source["kind"] == "web" and not listing
            commercial = price_record(
                val, "openapi_products" if supplement else "web" if direct_web else "price_list"
            )
            if supplement:
                commercial["source_terms"] = {
                    "vi_products": True,
                    "region": supplement["region"],
                    "order": supplement["status"] == "order",
                }
            if row["raw"].get("source_terms"):
                commercial["source_terms"] = row["raw"]["source_terms"]
            descriptive = {
                f: row["raw"][f]
                for f in ("available_quantity", "lead_time_days")
                if row["raw"].get(f) and commercial.get(f) is None
            }
            observed = quotes.get(ident)
            if observed and (
                any(
                    # Единица только из /products сама по себе не меняет упаковку XML.
                    getattr(observed, field) != commercial[field]
                    for field in ("price_unit", "price_quantity", "pack_quantity", "currency")
                    if field not in ("price_unit", "price_quantity")
                    or commercial[field] is not None
                )
            ):
                reset.add(key)
            elif observed and observed.supplement:
                # У products нет части полей XML (например, model). Идентификатор страницы,
                # SKU и производитель подтверждают переход между каналами одной серии.
                if same_listing(row["raw"], observed.product, key):
                    reset.discard(key)
                else:
                    reset.add(key)
            elif (
                observed
                and observed.params is not None
                and observed.params != row["raw"].get("param")
            ):
                reset.add(key)
            if (
                observed
                and key not in reset
                and observed.region == source["config"].get("region_id", MOSCOW)
            ):
                if any(
                    (observed.product.get("prices") or {}).get(k) for k in ("price", "basePrice")
                ):
                    descriptive.update(
                        quote_terms(commercial, observed.product, key, observed.region)
                    )
            signature = commercial_hash(commercial, descriptive)
            if old:
                description = hash(
                    tuple(offer_values[k] for k in _DESCRIPTION[:-1])
                    + (val.get("is_available_in_source", True),)
                )
                totals["changed_items"] += int(
                    old.value_hash != signature
                    or description != old.description
                    or row.get("parameters_changed", False)
                )
                totals["price_changes"] += int(tuple(commercial[k] for k in _PRICES) != old.prices)
            if old and old.value_hash == signature:
                version_id = old.version_id
                totals["unchanged_prices"] += 1
            else:
                version_id = uuid4()
                # В одном пакете бывают строки с особыми условиями и без них.
                # Для INSERT набор колонок одинаков. Отпечаток выше сохраняет прежний формат.
                commercial.setdefault("source_terms", None)
                new_versions.append(
                    {
                        "id": version_id,
                        "offer_id": ident,
                        "value_hash": signature,
                        **(
                            {"created_at": offer_values["last_seen_at"]}
                            if listing
                            else {"created_at": datetime.now(UTC)}
                            if source.get("adapter") == "adl"
                            else {}
                        ),
                        **commercial,
                    }
                )
                if old:
                    totals["changed_prices"] += 1
            links[key] = (ident, version_id)
            updates.append(
                {
                    **offer_values,
                    "current_version_id": version_id,
                    "is_available_in_source": val.get("is_available_in_source", True),
                }
            )
        if new_offers:
            await conn.execute(insert(offers), new_offers)
        if new_versions:
            await conn.execute(insert(versions), new_versions)
        statement = upsert(offers).values(updates)
        editable = set(updates[0]) - {
            "id",
            "source_id",
            "supplier_id",
            "source_item_key",
            "product_id",
        }
        await conn.execute(
            statement.on_conflict_do_update(
                index_elements=[offers.c.id],
                set_={
                    **{f: statement.excluded[f] for f in editable},
                    "last_seen_at": statement.excluded.last_seen_at if listing else func.now(),
                    "updated_at": func.now(),
                },
            )
        )
        totals["new_offers"] += len(new_offers)
        totals["updated_offers"] += len(rows) - len(new_offers)
        totals["new_versions"] += len(new_versions)


async def latest(conn: AsyncConnection, source_id: UUID) -> dict | None:
    row = (
        (
            await conn.execute(
                select(price_lists)
                .where(
                    price_lists.c.source_id == source_id,
                    price_lists.c.is_current.is_(True),
                )
                .order_by(price_lists.c.created_at.desc(), price_lists.c.id.desc())
                .limit(1)
            )
        )
        .mappings()
        .one_or_none()
    )
    return dict(row) if row else None
