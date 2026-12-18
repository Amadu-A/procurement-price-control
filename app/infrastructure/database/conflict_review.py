# app/infrastructure/database/conflict_review.py
"""Повторное применение отложенных строк 0016 из принятого файла без скачивания и VLM."""

import asyncio
from collections import Counter

from sqlalchemy import select, text

from app.application.source_ports import SourcePriceList
from app.domain.catalog import fingerprint
from app.infrastructure.database.jobs import Conflict, log
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.schema import (
    jobs,
    observations,
    offers,
    price_lists,
    sources,
    suppliers,
)
from app.infrastructure.database.schema import source_conflicts as reviews
from app.infrastructure.database.source_conflicts import item_key, sync_counts
from app.infrastructure.storage import digest


def verify_rows(item, source, current):
    """Формат отпечатка строго соответствует опубликованной версии 0016."""
    evidence = item["evidence"]
    rows, before = evidence["rows"], evidence["before"]
    signature = fingerprint(
        [
            before.get("version_id"),
            before.get("product_id"),
            [dict(r, row=None, primary=None) for r in rows],
            evidence["source_revision"],
        ]
    )
    if (
        item["fingerprint"] != signature
        or source["revision"] != evidence["source_revision"]
        or not rows
        or not any(r["primary"] for r in rows)
        or any(item_key(r) != item["source_item_key"] for r in rows)
    ):
        raise Conflict("Не совпадают отпечаток, источник или ключ сохранённой записи")
    if current != (item["offer_id"], item["version_id"], item["product_id"]):
        raise Conflict("Привязка или версия предложения изменилась вне публикации")
    return rows


async def validate_file(storage, price, checked):
    if not price["path"] or price["removed_at"]:
        raise Conflict("Принятый исходный файл отсутствует")
    path = storage.path(price["path"])
    stat = path.stat()
    key = (price["id"], price["sha256"], stat.st_size, stat.st_mtime_ns, stat.st_ino)
    if key not in checked:
        if (
            stat.st_size != price["size"]
            or await asyncio.to_thread(digest, path) != price["sha256"]
        ):
            raise Conflict("Контрольная сумма принятого прайса не совпадает")
        checked.add(key)


async def effective(conn, source, price, batch):
    """В полном снимке отсутствие означает снятие. В частичном ищем более новый ключ."""
    keys = [r["source_item_key"] for r in batch]
    current = {
        key: (ident, version, pid)
        for key, ident, version, pid in await conn.execute(
            select(
                offers.c.source_item_key,
                offers.c.id,
                offers.c.current_version_id,
                offers.c.product_id,
            )
            .where(offers.c.source_id == source["id"], offers.c.source_item_key.in_(keys))
            .with_for_update()
        )
    }
    replaced = set(
        await conn.scalars(
            select(observations.c.source_item_key)
            .join(price_lists, price_lists.c.id == observations.c.price_list_id)
            .where(
                observations.c.source_id == source["id"],
                observations.c.source_item_key.in_(keys),
                observations.c.offer_id.in_([r[0] for r in current.values()])
                if len(current) == len(keys)
                else True,
                observations.c.is_primary,
                price_lists.c.accepted_at >= price["accepted_at"],
            )
        )
    )
    archived = await conn.scalar(
        select(suppliers.c.archived_at).where(suppliers.c.id == source["supplier_id"])
    )
    full = source["full_catalog"] or source["kind"] == "openapi"
    expired = archived or (not price["is_current"] and full)
    states = {}
    rows = []
    for item in batch:
        key = item["source_item_key"]
        if key in replaced:
            states[key] = "superseded"
        elif expired:
            states[key] = "expired"
        else:
            rows.extend(verify_rows(item, source, current.get(key, (None, None, None))))
            states[key] = "applied"
    return states, rows


async def apply_batch(conn, store, limit, checked):
    await catalog_lock(conn)
    pending = reviews.c.decision.is_(None)
    pid = await conn.scalar(
        select(reviews.c.price_list_id).where(pending).order_by(reviews.c.price_list_id).limit(1)
    )
    if not pid:
        return None
    price = (
        (await conn.execute(select(price_lists).where(price_lists.c.id == pid).with_for_update()))
        .mappings()
        .one()
    )
    sid = price["source_id"]
    source = (
        (await conn.execute(select(sources).where(sources.c.id == sid).with_for_update()))
        .mappings()
        .one()
    )
    active = await conn.scalar(
        select(jobs.c.id)
        .where(jobs.c.source_id == sid, jobs.c.status.in_(("queued", "running")))
        .limit(1)
    )
    if active or not price["accepted_at"]:
        raise Conflict("Источник обновляется или ещё не принят")
    batch = (
        (
            await conn.execute(
                select(reviews)
                .where(reviews.c.price_list_id == pid, pending)
                .order_by(reviews.c.source_item_key)
                .limit(limit)
                .with_for_update()
            )
        )
        .mappings()
        .all()
    )
    if any(item["source_id"] != sid for item in batch):
        raise Conflict("Прайс принадлежит другому источнику")
    states, rows = await effective(conn, source, price, batch)
    result = {}
    if rows:
        await validate_file(store.storage, price, checked)
        parsed = SourcePriceList(price["price_date"], rows, [], {}, [], price["parser_version"])
        result = await store.publisher.publish(conn, dict(source, recovery=True), parsed, pid)
    links = result.get("links", {})
    positions = {item_key(row): i for i, row in enumerate(rows) if row["primary"]}
    positions.update(result.get("selected", {}))
    decisions = []
    offset = 0
    for item in batch:
        key = item["source_item_key"]
        applied = states[key] == "applied"
        decisions.append(
            dict(
                ident=item["id"],
                decision=states[key],
                offer=links[key][0] if applied else None,
                selected=positions[key] - offset if applied else None,
            )
        )
        if applied:
            offset += len(item["evidence"]["rows"])
    await conn.execute(
        text("""UPDATE source_conflicts SET decision=:decision,result_offer_id=:offer,
        selected_row=:selected,actor='automatic',decided_at=clock_timestamp()
        WHERE id=:ident AND decision IS NULL"""),
        decisions,
    )
    await sync_counts(conn, pid)
    metrics = Counter(states.values())
    metrics.update(
        {
            k: result.get(k, 0)
            for k in ("new_versions", "new_offers", "new_products", "reassigned_offers")
        }
    )
    await log(
        conn,
        "source_recovery",
        "automatic",
        "succeeded",
        source_id=sid,
        object_id=pid,
        details=dict(metrics),
    )
    return metrics


async def apply_source_updates(store, batch_size: int, report=None):
    """Решение и наблюдение фиксируются одним коммитом. Повтор начинает с первой незакрытой строки."""
    if not 1 <= batch_size <= 1000:
        raise ValueError("Размер пакета должен быть от 1 до 1000")
    checked = set()
    stats = Counter(applied=0, superseded=0, expired=0, new_versions=0)
    while True:
        async with store.jobs.engine.begin() as conn:
            metrics = await apply_batch(conn, store, batch_size, checked)
        if metrics is None:
            return dict(stats)
        stats.update(metrics)
        if report:
            report({"batch": dict(metrics), "total": dict(stats)})
