# app/infrastructure/database/ldrf_snapshot.py
"""Контроль смены идентификаторов и прав на выгрузку ЛД под блокировкой публикации."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.application.source_ports import LdrfReview, SourceFormatError, SourcePriceList
from app.domain.completeness import issues
from app.infrastructure.database.schema import observations, offers


def check_keys(existing: dict[str, str], incoming: dict[str, str]) -> None:
    for key in existing.keys() & incoming.keys():
        if existing[key] != incoming[key]:
            raise SourceFormatError(f"ЛД · изменился артикул у id {key}. Требуется сверка")
    # SKU может относиться к двум разным исполнениям с самостоятельными ID.
    removed = {existing[k] for k in existing.keys() - incoming.keys()}
    for key in incoming.keys() - existing.keys():
        if incoming[key] in removed:
            raise SourceFormatError(f"ЛД · у прежнего артикула новый id {key}. Требуется сверка")


async def verify_ldrf(
    conn: AsyncConnection,
    source: dict,
    parsed: SourcePriceList,
    previous: dict | None,
    *,
    approved: bool,
) -> dict:
    skus = parsed.rows.skus
    existing = dict(
        (
            await conn.execute(
                select(offers.c.source_item_key, offers.c.supplier_article).where(
                    offers.c.source_id == source["id"]
                )
            )
        ).all()
    )
    check_keys(existing, skus)
    old = (
        set(
            await conn.scalars(
                select(observations.c.source_item_key).where(
                    observations.c.price_list_id == previous["id"], observations.c.is_primary
                )
            )
        )
        if previous
        else set()
    )
    retained = {"previous_items": len(old), "unique_items": len(old & skus.keys())}
    new = parsed.counts
    if not skus or new.get("errors"):
        raise SourceFormatError("ЛД · недопустимый снимок")
    if approved:
        return retained
    baseline = previous["summary"] if previous else {}
    reasons = issues(new, baseline, source["config"], retained)
    for field, label in (("stock_rows", "остатков"), ("tariff_personal", "персональных цен")):
        before, after = baseline.get(field, 0), new.get(field, 0)
        if (before and 2 * after < before) or (not previous and not after):
            reasons.append(f"Проверьте доступность {label} ЛД ({before} → {after})")
    if reasons:
        raise LdrfReview(". ".join(reasons))
    return retained


async def previous_ldrf(conn: AsyncConnection, source_id: UUID, ident: UUID, sha: str) -> dict:
    from app.infrastructure.database.ldrf_registration import _previous

    target = await _previous(conn, source_id, ident)
    if target["sha256"] != sha:
        raise SourceFormatError("Сохранённый прайс ЛД изменился")
    return target
