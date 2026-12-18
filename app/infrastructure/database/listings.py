# app/infrastructure/database/listings.py
"""Регистрация управляемых источников и промежуточное хранение страниц до публикации."""

from collections import defaultdict
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import delete, func, insert, or_, select, text, update

from app.domain.source_schedule import next_check
from app.infrastructure.database.jobs import Conflict, NotFound, log, now
from app.infrastructure.database.schema import (
    jobs,
    listing_pages,
    outbox,
    sources,
    suppliers,
)


class Listings:
    def __init__(self, queue):
        self.queue = queue
        self.engine = queue.engine

    async def configured(self, key):
        async with self.engine.connect() as conn:
            return bool(
                await conn.scalar(select(sources.c.id).where(sources.c.adapter == key).limit(1))
            )

    async def register(self, slug, title, site, profile):
        """Не сдвигает уже установленный срок, в том числе пропущенный при простое."""
        async with self.engine.begin() as conn:
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": "listing:" + slug}
            )
            existing = (
                (
                    await conn.execute(
                        select(suppliers)
                        .where(
                            or_(
                                suppliers.c.slug == slug,
                                func.lower(suppliers.c.name) == title.lower(),
                                func.rtrim(func.lower(suppliers.c.website_url), "/")
                                == site.rstrip("/"),
                                suppliers.c.id.in_(
                                    select(sources.c.supplier_id).where(
                                        sources.c.adapter == profile["adapter"]
                                    )
                                ),
                            )
                        )
                        .with_for_update()
                    )
                )
                .mappings()
                .all()
            )
            if len(existing) > 1 or existing and existing[0]["archived_at"]:
                raise Conflict("Неоднозначный или архивный поставщик каталога")
            if existing:
                supplier = existing[0]["id"]
            else:
                supplier = uuid4()
                await conn.execute(
                    insert(suppliers).values(id=supplier, slug=slug, name=title, website_url=site)
                )
            old = (
                (
                    await conn.execute(
                        select(sources)
                        .where(
                            sources.c.supplier_id == supplier,
                            or_(
                                sources.c.code == profile["code"],
                                sources.c.adapter == profile["adapter"],
                            ),
                        )
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if old:
                if (
                    old["adapter"] != profile["adapter"]
                    or old["code"] != profile["code"]
                    or old["full_catalog"]
                ):
                    raise Conflict("Ключ серии уже занят другим профилем")
                if old["config"].get("price_region") != profile["config"]["price_region"]:
                    raise Conflict(
                        "Изменение региона действующей серии требует отдельной сверки остатков"
                    )
                if old["config"] != profile["config"]:
                    if await conn.scalar(
                        select(jobs.c.id).where(
                            jobs.c.source_id == old["id"], jobs.c.status.in_(("running", "queued"))
                        )
                    ):
                        raise Conflict("Реестр изменился во время обхода")
                    await conn.execute(
                        update(sources)
                        .where(sources.c.id == old["id"])
                        .values(config=profile["config"], revision=old["revision"] + 1)
                    )
                return old["id"]
            ident = uuid4()
            await conn.execute(
                insert(sources).values(
                    id=ident,
                    supplier_id=supplier,
                    **profile,
                    next_refresh_at=next_check(profile, now(), self.queue.timezone),
                )
            )
            await log(
                conn,
                "source_create",
                "bootstrap",
                "succeeded",
                supplier_id=supplier,
                source_id=ident,
            )
            return ident

    async def checkpoints(self, job):
        async with self.engine.connect() as conn:
            history = defaultdict(list)
            for key, entry in await conn.execute(
                select(listing_pages.c.category, listing_pages.c.checkpoint)
                .where(listing_pages.c.job_id == job["id"])
                .order_by(listing_pages.c.category, listing_pages.c.number)
            ):
                history[key].append(entry)
            return history

    async def save(self, job, category, checkpoint, items, progress):
        async with self.engine.begin() as conn:
            await self.queue.lock_active(conn, job)
            await conn.execute(
                insert(listing_pages).values(
                    job_id=job["id"],
                    category=category,
                    number=checkpoint["number"],
                    checkpoint=checkpoint,
                    records=items,
                )
            )
            await conn.execute(
                update(jobs)
                .where(jobs.c.id == job["id"])
                .values(
                    progress=progress,
                    updated_at=func.now(),
                    lease_until=now() + timedelta(seconds=120),
                )
            )
            if checkpoint.get("error"):
                await log(
                    conn,
                    "listing_page",
                    job["actor"],
                    "failed",
                    job_id=job["id"],
                    source_id=job["source_id"],
                    details=checkpoint,
                )

    async def heartbeat(self, job):
        async with self.engine.begin() as conn:
            renewed = await conn.scalar(
                update(jobs)
                .where(
                    jobs.c.id == job["id"],
                    jobs.c.status == "running",
                    jobs.c.lease_token == job["lease_token"],
                )
                .values(lease_until=now() + timedelta(seconds=120))
                .returning(jobs.c.id)
            )
            if not renewed:
                raise Conflict("Обход отменён или передан другому обработчику")

    async def blocked(self, job, error, metrics):
        async with self.engine.begin() as conn:
            await self.queue.lock_active(conn, job)
            until = now() + timedelta(seconds=error.retry_after) if error.retry_after else None
            await conn.execute(
                update(jobs)
                .where(jobs.c.id == job["id"])
                .values(
                    retry_at=until,
                    progress=jobs.c.progress.concat(
                        dict(
                            stage="Обход остановлен",
                            incomplete=True,
                            network=dict(metrics),
                            http_status=error.http_status,
                            retry_at=until.isoformat() if until else None,
                            reason=str(error),
                        )
                    ),
                )
            )

    async def grouped(self, job_id):
        """Внешняя сортировка PostgreSQL. В Python хранится только один код с его вхождениями."""
        query = text("""
            SELECT r.value FROM listing_pages p CROSS JOIN LATERAL jsonb_array_elements(p.records)
              WITH ORDINALITY AS r(value,pos) WHERE job_id=:job
            ORDER BY r.value->>'code', r.value->>'observed_at', p.category,p.number,r.pos
        """)
        async with self.engine.connect() as conn:
            async with conn.stream_scalars(query, {"job": job_id}) as cursor:
                records = []
                async for record in cursor:
                    if records and record["code"] != records[0]["code"]:
                        yield records
                        records = []
                    records.append(record)
                if records:
                    yield records

    async def latest(self, source_id):
        async with self.engine.connect() as conn:
            ident = await conn.scalar(
                select(jobs.c.id)
                .where(jobs.c.source_id == source_id)
                .order_by(jobs.c.created_at.desc())
                .limit(1)
            )
        return await self.queue.get(ident) if ident else None

    async def control(self, ident, actor, resume):
        async with self.engine.begin() as conn:
            source_id = await conn.scalar(select(jobs.c.source_id).where(jobs.c.id == ident))
            if not source_id:
                raise NotFound("Обход не найден")
            revision = await self.queue.lock_source(conn, source_id)
            last = (
                (
                    await conn.execute(
                        select(jobs)
                        .where(jobs.c.source_id == source_id)
                        .order_by(jobs.c.created_at.desc())
                        .limit(1)
                        .with_for_update()
                    )
                )
                .mappings()
                .one()
            )
            if last["id"] != ident or not last["parameters"].get("listing"):
                raise Conflict("Можно управлять только последним обходом")
            if resume:
                if (
                    last["status"] not in ("failed", "cancelled")
                    or revision != last["parameters"]["retry_revision"]
                ):
                    raise Conflict("Профиль изменён или обход не остановлен")
                if last["retry_at"] and last["retry_at"] > now():
                    raise Conflict("Срок ожидания поставщика ещё не истёк")
                await conn.execute(
                    delete(listing_pages).where(
                        listing_pages.c.job_id == ident,
                        listing_pages.c.checkpoint["state"].astext == "error",
                    )
                )
                await conn.execute(
                    update(jobs)
                    .where(jobs.c.id == ident)
                    .values(
                        status="queued",
                        attempts=0,
                        retry_at=None,
                        finished_at=None,
                        error=None,
                        progress={**last["progress"], "stage": "Продолжение обхода"},
                    )
                )
                await conn.execute(
                    update(outbox).where(outbox.c.job_id == ident).values(sent_at=None)
                )
            else:
                if last["status"] not in ("running", "queued"):
                    raise Conflict("Обход уже завершён")
                await conn.execute(
                    update(jobs)
                    .where(jobs.c.id == ident)
                    .values(
                        status="cancelled",
                        lease_until=None,
                        lease_token=None,
                        finished_at=now(),
                        progress={
                            **last["progress"],
                            "stage": "Остановлено оператором",
                            "incomplete": True,
                        },
                    )
                )
                await conn.execute(
                    update(outbox).where(outbox.c.job_id == ident).values(sent_at=now())
                )
            await log(
                conn,
                "listing_resume" if resume else "listing_cancel",
                actor,
                "succeeded",
                job_id=ident,
                source_id=source_id,
            )
