# app/infrastructure/database/petrovich_registry.py
"""Один нарастающий прайс на задание. Фиксация партии и смена стадии неделимы."""

import asyncio
import hashlib
import json
from datetime import timedelta
from decimal import Decimal
from time import monotonic
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import case, delete, func, insert, select, update

from app.application.source_ports import SourceFormatError
from app.infrastructure.database.jobs import Conflict, log, now
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.schema import (
    jobs,
    listing_pages,
    observations,
    offers,
    price_lists,
    sources,
    versions,
)


def require(ok, reason):
    if not ok:
        raise SourceFormatError(reason)


def line(data):
    return (
        json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()


def content(raw):
    return {k: v for k, v in raw.items() if not k.startswith("_") and k != "source_terms"}


def items(price_id):
    return (
        select(observations)
        .where(observations.c.price_list_id == price_id)
        .order_by(observations.c.row_number)
    )


class RegistryPublication:
    """Состояние хеша локально одному исполнителю. После сбоя восстанавливается из наблюдений."""

    def __init__(self, imports):
        self.imports = imports
        self.engine = imports.jobs.engine
        self.digest = hashlib.sha256()
        self.size = 0

    def append(self, raw):
        block = line(content(raw))
        self.digest.update(block)
        self.size += len(block)

    async def restore(self, job, ids):
        page = listing_pages.c
        async with self.engine.connect() as conn:
            plan = (
                await conn.execute(
                    select(page.checkpoint, page.records).where(
                        page.job_id == job["id"], page.category == "@plan", page.number == 1
                    )
                )
            ).one_or_none()
            require(
                plan
                and plan.records == ids
                and plan.checkpoint["state"] == "plan"
                and all(
                    plan.checkpoint.get(k) == job["parameters"].get(k)
                    for k in (
                        "parser_version",
                        "registry_sha256",
                        "price_region",
                        "retry_revision",
                        "city_code",
                        "coverage",
                    )
                ),
                "Не совпали план, регион или версия задания",
            )
            rows = await conn.stream(
                select(listing_pages)
                .where(page.job_id == job["id"], page.category != "@plan")
                .order_by(
                    case((page.category.like("card-%"), 1), else_=0),
                    page.checkpoint["sequence"].as_integer(),
                    page.category,
                    page.number,
                )
            )
            async for row in rows:
                entry = row.checkpoint
                require(
                    entry.get("number") == row.number
                    and (
                        (entry.get("state") == "card" and len(row.records) == 1)
                        or (entry.get("state") in ("page", "published") and not row.records)
                    ),
                    "Несовместимая контрольная точка страницы или товара",
                )
                yield row.category, entry, row.records

    async def metrics(self, job):
        async with self.engine.connect() as conn:
            price = (
                await conn.execute(select(price_lists).where(price_lists.c.job_id == job["id"]))
            ).one_or_none()
            if price is None:
                return {}
            require(
                price.source_id == job["source_id"]
                and price.is_current
                and price.summary.get("incomplete"),
                "Снимок уже закрыт или замещён",
            )
            async for item in await conn.stream(items(price.id)):
                self.append(item.original_payload)
            require(
                self.digest.hexdigest() == price.sha256 and self.size == price.size,
                "Изменились ранее принятые партии",
            )
            return price.summary["publication"]

    async def publish(self, job, source, parsed, report):
        start = monotonic()
        price_id = report.get("price_list_id")
        codes = [row["source_key"] for row in parsed.rows]
        async with self.engine.begin() as conn:
            await catalog_lock(conn)
            await self.imports.lock_revision(conn, job, source)
            current = (
                await conn.execute(
                    select(price_lists)
                    .where(price_lists.c.source_id == source["id"], price_lists.c.is_current)
                    .with_for_update()
                )
            ).one_or_none()
            prev = {}
            if price_id:
                if not current or str(current.id) != price_id or current.job_id != job["id"]:
                    raise Conflict("Изменился текущий прайс реестра")
                prev = current.summary["publication"]
                require(
                    current.sha256 == self.digest.hexdigest()
                    and report["cards_published"] == prev["cards_published"],
                    "Изменился состав принятой партии",
                )
                ident = current.id
            else:
                ident = uuid4()
                if current:
                    await conn.execute(
                        update(price_lists)
                        .where(price_lists.c.id == current.id)
                        .values(is_current=False)
                    )
                await conn.execute(
                    insert(price_lists).values(
                        id=ident,
                        job_id=job["id"],
                        source_id=source["id"],
                        source_url=source["url"],
                        sha256=self.digest.hexdigest(),
                        size=0,
                        filename="petrovich.jsonl",
                        origin="website",
                        received_at=now(),
                        parser_version=parsed.parser_version,
                        is_current=True,
                        summary={},
                    )
                )
            page = listing_pages.c
            changed = await conn.execute(
                update(listing_pages)
                .where(
                    page.job_id == job["id"],
                    page.number == 1,
                    page.category.in_(["card-" + code for code in codes]),
                    page.checkpoint["state"].astext == "card",
                )
                .values(checkpoint=page.checkpoint.concat({"state": "published"}), records=[])
            )
            if changed.rowcount != len(codes):
                raise Conflict("Партия уже записана или не подготовлена")
            result = await self.imports.publisher.publish(conn, source, parsed, ident)
            stored = (
                await conn.execute(
                    items(ident).where(observations.c.row_number > prev.get("cards_published", 0))
                )
            ).all()
            require(
                [r.source_item_key for r in stored] == codes, "Расхождение кодов при публикации"
            )
            for r, original in zip(stored, parsed.rows, strict=True):
                require(
                    r.original_payload["param"] == original["raw"]["param"],
                    "Изменились исходные свойства",
                )
                self.append(r.original_payload)
            metrics = {
                k: prev.get(k, 0) + v for k, v in result.items() if isinstance(v, (int, float))
            }
            metrics.update(
                price_list_id=str(ident),
                price_region=result["price_region"],
                batches=prev.get("batches", 0) + 1,
                cards_published=prev.get("cards_published", 0) + len(codes),
                saved_pairs=prev.get("saved_pairs", 0)
                + sum(len(r.original_payload["param"]) for r in stored),
                supplier_products=result["supplier_products"],
                last_write_msk=now()
                .astimezone(ZoneInfo("Europe/Moscow"))
                .strftime("%d.%m.%Y %H:%M:%S"),
                publish_seconds=round(prev.get("publish_seconds", 0) + monotonic() - start, 3),
            )
            progress = dict(
                report, **metrics, product_rows=metrics["cards_published"], stage="Партия записана"
            )
            await conn.execute(
                update(price_lists)
                .where(price_lists.c.id == ident)
                .values(
                    sha256=self.digest.hexdigest(),
                    size=self.size,
                    summary={**progress, "publication": metrics},
                    accepted_at=func.clock_timestamp(),
                )
            )
            await conn.execute(
                update(jobs)
                .where(jobs.c.id == job["id"])
                .values(progress=progress, updated_at=func.clock_timestamp())
            )
            await log(
                conn,
                "listing_batch",
                job["actor"],
                "succeeded",
                source_id=source["id"],
                job_id=job["id"],
                details=progress,
            )
            return metrics

    async def export(self, conn, price_id, locations, path):
        seen = set()
        pairs = active = priced = 0
        digest = hashlib.sha256()
        query = (
            select(
                observations.c.id,
                observations.c.original_payload,
                offers.c.source_item_key,
                offers.c.is_available_in_source,
                versions.c.retail_price,
                versions.c.currency,
                versions.c.vat_mode,
                versions.c.price_unit,
            )
            .select_from(observations)
            .join(
                offers,
                (offers.c.id == observations.c.offer_id)
                & (offers.c.source_id == observations.c.source_id)
                & (offers.c.current_version_id == observations.c.offer_version_id),
            )
            .join(versions, versions.c.id == offers.c.current_version_id)
            .where(observations.c.price_list_id == price_id)
            .order_by(observations.c.row_number)
        )
        rows = await conn.stream(query)
        with path.open("wb") as out:
            async for row in rows:
                data = content(row.original_payload)
                code = data["code"]
                require(
                    code in locations and code not in seen and row.source_item_key == code,
                    "Лишний, подменённый или повторный код",
                )
                seen.add(code)
                price = Decimal(data["retail"]) if data["retail"] is not None else None
                require(
                    row.retail_price == price
                    and row.currency == "RUB"
                    and row.vat_mode == "unknown"
                    and row.price_unit == data["unit"]
                    and row.is_available_in_source == (data["availability"] is not False),
                    "Не подтверждены цена, единица или доступность",
                )
                links = [list(pair) for pair in locations[code]]
                if data["locations"] != links:
                    groups = list(dict.fromkeys(category for category, _ in links))
                    extra = dict(locations=links, categories=groups)
                    data.update(extra)
                    await conn.execute(
                        update(observations)
                        .where(observations.c.id == row.id)
                        .values(original_payload=observations.c.original_payload.concat(extra))
                    )
                pairs += len(data["param"])
                active += row.is_available_in_source
                priced += price is not None
                block = line(data)
                digest.update(block)
                out.write(block)
        require(seen == locations.keys(), "Не все коды связаны с актуальными предложениями")
        return digest.hexdigest(), dict(
            product_rows=len(seen),
            active_offers=active,
            unavailable=len(seen) - active,
            saved_pairs=pairs,
            retail_prices=priced,
        )

    async def finish(self, job, source, report, locations):
        from uuid import UUID

        ident = UUID(report["price_list_id"])
        path = self.imports.storage.staging(job["id"]).with_suffix(f".{job['lease_token']}.jsonl")
        try:
            async with self.engine.begin() as conn:
                sha, checks = await self.export(conn, ident, locations, path)
                require(
                    checks["product_rows"] == report["cards_published"] == report["unique_codes"]
                    and checks["saved_pairs"] == report["pairs"]
                    and checks["retail_prices"] == report["retail_prices"],
                    "Не совпали количества товаров, характеристик или цен",
                )
                await self.imports.lock_revision(conn, job, source)
                relative = await asyncio.to_thread(
                    self.imports.storage.keep, path, source["id"], sha, "undated", extension="jsonl"
                )
                elapsed = (now() - job["created_at"]).total_seconds()
                summary = dict(
                    report,
                    **checks,
                    registry=source["config"]["registry"],
                    incomplete=False,
                    reconciled=True,
                    filename="petrovich.jsonl",
                    sha256=sha,
                    file_format="jsonl",
                    source_revision=source["revision"],
                )
                summary["elapsed_seconds"] = int(elapsed)
                if elapsed >= timedelta(days=7).total_seconds():
                    summary["limitation"] = (
                        "Обход занял неделю или дольше. Расписание приостановлено."
                    )
                    await conn.execute(
                        update(sources)
                        .where(sources.c.id == source["id"])
                        .values(
                            config={**source["config"], "listing_activated": False},
                            next_refresh_at=None,
                            refresh_interval_hours=0,
                        )
                    )
                updated = await conn.execute(
                    update(price_lists)
                    .where(
                        price_lists.c.id == ident,
                        price_lists.c.job_id == job["id"],
                        price_lists.c.is_current,
                    )
                    .values(
                        sha256=sha,
                        size=path.stat().st_size,
                        summary=summary,
                        path=relative,
                        accepted_at=func.clock_timestamp(),
                    )
                )
                if updated.rowcount != 1:
                    raise Conflict("Изменился прайс реестра")
                await conn.execute(
                    delete(listing_pages).where(
                        listing_pages.c.job_id == job["id"], listing_pages.c.category.like("card-%")
                    )
                )
                await self.imports.jobs.finish(conn, job, summary=summary)
        finally:
            path.unlink(missing_ok=True)
