# app/infrastructure/database/imports.py
"""Пакетная публикация снимка и неизменяемая история цен."""

from collections.abc import Iterator
from decimal import Decimal, InvalidOperation
from uuid import UUID, uuid4

from sqlalchemy import func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.domain.catalog import fingerprint, identity_key, normalized
from app.domain.completeness import issues
from app.infrastructure.database.schema import (
    manufacturers,
    observations,
    offers,
    price_lists,
    products,
    versions,
)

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


def pages[T](data: list[T], size: int) -> Iterator[list[T]]:
    for start in range(0, len(data), size):
        yield data[start : start + size]


def item_key(row: dict) -> str:
    return row.get("source_key") or row["values"]["ens_number"]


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
        {name: values.get(name) for name in ("listed_price", "price_without_vat", "price_with_vat")}
    )
    try:
        for field in _DECIMALS:
            if data[field] is not None:
                number = Decimal(str(data[field]))
                if not number.is_finite() or number < 0:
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
    if not source["full_catalog"]:
        return
    reasons = issues(parsed.counts, previous["summary"], source["config"], retained)
    if reasons:
        raise SourceFormatError(". ".join(reasons))


class Publisher:
    def __init__(self, batch_size: int) -> None:
        self.batch_size = batch_size

    async def publish(
        self,
        conn: AsyncConnection,
        source: dict,
        parsed: SourcePriceList,
        price_id: UUID,
    ) -> dict:
        primary = [row for row in parsed.rows if row["primary"]]
        links: dict[str, tuple[UUID, UUID]] = {}
        totals = {
            "new_products": 0,
            "updated_offers": 0,
            "new_offers": 0,
            "new_versions": 0,
            "changed_prices": 0,
            "unchanged_prices": 0,
        }
        for batch in pages(primary, self.batch_size):
            await self.apply_batch(conn, source, batch, links, totals)
        for batch in pages(parsed.rows, self.batch_size):
            await conn.execute(
                insert(observations),
                [
                    {
                        "source_id": source["id"],
                        "price_list_id": price_id,
                        "offer_id": links[item_key(row)][0],
                        "offer_version_id": links[item_key(row)][1],
                        "sheet_name": row["sheet"],
                        "row_number": row["row"],
                        "source_item_key": item_key(row),
                        "original_payload": {
                            **row["raw"],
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
        if source["full_catalog"]:
            present = select(observations.c.offer_id).where(
                observations.c.price_list_id == price_id
            )
            await conn.execute(
                update(offers)
                .where(
                    offers.c.source_id == source["id"],
                    offers.c.id.not_in(present),
                    offers.c.is_available_in_source.is_(True),
                )
                .values(is_available_in_source=False, updated_at=func.now())
            )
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

    async def apply_batch(
        self,
        conn: AsyncConnection,
        source: dict,
        rows: list[dict],
        links: dict[str, tuple[UUID, UUID]],
        totals: dict,
    ) -> None:
        existing = await conn.execute(
            select(
                offers,
                versions.c.value_hash,
            )
            .outerjoin(versions, offers.c.current_version_id == versions.c.id)
            .where(
                offers.c.source_id == source["id"],
                offers.c.source_item_key.in_([item_key(r) for r in rows]),
            )
        )
        current = {r["source_item_key"]: r for r in existing.mappings()}
        product_ids = await self.ensure_products(conn, source["id"], rows, current, totals)
        new_offers, new_versions, updates = [], [], []
        for row in rows:
            val = row["values"]
            key = item_key(row)
            old = current.get(key)
            if old:
                for field, old_name in (
                    ("mpn", "mpn_raw"),
                    ("manufacturer", "original_manufacturer"),
                ):
                    if (
                        old[old_name]
                        and val.get(field)
                        and normalized(old[old_name]) != normalized(val[field])
                    ):
                        raise SourceFormatError(
                            f"Позиция {key}: код повторно использован для другого товара"
                        )
            ident = old["id"] if old else uuid4()
            product_id = (
                old["product_id"] if old else product_ids[identity_key(source["id"], key, val)]
            )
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
                "original_name": val["name"],
                "original_manufacturer": val.get("manufacturer"),
                "original_brand": val.get("brand"),
                "source_group_path": " / ".join(val.get("category_path", [])) or None,
                "product_url": val.get("info_url"),
            }
            if not old:
                new_offers.append(offer_values)
            commercial = price_record(val, "web" if source["kind"] == "web" else "price_list")
            signature = fingerprint(commercial)
            if old and old["value_hash"] == signature:
                version_id = old["current_version_id"]
                totals["unchanged_prices"] += 1
            else:
                version_id = uuid4()
                new_versions.append(
                    {
                        "id": version_id,
                        "offer_id": ident,
                        "value_hash": signature,
                        **commercial,
                    }
                )
                if old:
                    totals["changed_prices"] += 1
            links[key] = (ident, version_id)
            updates.append(
                {**offer_values, "current_version_id": version_id, "is_available_in_source": True}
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
                    "last_seen_at": func.now(),
                    "updated_at": func.now(),
                },
            )
        )
        totals["new_offers"] += len(new_offers)
        totals["updated_offers"] += len(rows) - len(new_offers)
        totals["new_versions"] += len(new_versions)

    async def ensure_products(
        self,
        conn: AsyncConnection,
        source_id: UUID,
        rows: list[dict],
        current: dict,
        totals: dict,
    ) -> dict:
        missing = {}
        makers = {}
        for row in rows:
            if item_key(row) in current:
                continue
            val = row["values"]
            identity = identity_key(source_id, item_key(row), val)
            missing.setdefault(identity, val)
            if val.get("manufacturer"):
                makers.setdefault(normalized(val["manufacturer"]), val["manufacturer"])
        if not missing:
            return {}
        maker_ids = {}
        if makers:
            await conn.execute(
                upsert(manufacturers)
                .values(
                    [
                        {"id": uuid4(), "normalized_name": norm, "name": name}
                        for norm, name in sorted(makers.items())
                    ]
                )
                .on_conflict_do_nothing(index_elements=[manufacturers.c.normalized_name])
            )
            maker_ids = dict(
                (
                    await conn.execute(
                        select(
                            manufacturers.c.normalized_name,
                            manufacturers.c.id,
                        ).where(manufacturers.c.normalized_name.in_(makers))
                    )
                )
                .tuples()
                .all()
            )
        result = await conn.execute(
            upsert(products)
            .values(
                [
                    {
                        "id": uuid4(),
                        "identity_key": identity,
                        "name": val["name"],
                        "mpn": val.get("mpn"),
                        "normalized_mpn": normalized(val.get("mpn")) or None,
                        "unit": val.get("unit"),
                        "manufacturer_id": maker_ids.get(normalized(val.get("manufacturer"))),
                        "attributes": {
                            k: val[k]
                            for k in ("brand", "model", "series", "technical_characteristics")
                            if val.get(k)
                        },
                    }
                    for identity, val in sorted(missing.items())
                ]
            )
            .on_conflict_do_nothing(index_elements=[products.c.identity_key])
            .returning(products.c.id)
        )
        totals["new_products"] += len(result.all())
        return dict(
            (
                await conn.execute(
                    select(
                        products.c.identity_key,
                        products.c.id,
                    ).where(products.c.identity_key.in_(missing))
                )
            )
            .tuples()
            .all()
        )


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
