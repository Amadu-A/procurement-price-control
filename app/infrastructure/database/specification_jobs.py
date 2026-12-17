# app/infrastructure/database/specification_jobs.py
"""Идемпотентность, аренда и доступ владельца к фоновым заданиям без поставщика."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, insert, select, update

from app.infrastructure.database.jobs import Conflict, NotFound, log
from app.infrastructure.database.schema import jobs, outbox, requests


class SpecificationJobs:
    def __init__(self, repository):
        self.jobs = repository
        self.engine = repository.engine

    async def create(
        self,
        owner,
        kind,
        parameters,
        key,
        signature,
        *,
        previous_signature=None,
        ident=None,
        filename=None,
        total=0,
    ):
        ident = ident or uuid4()
        scope = f"{kind}:{owner}"
        async with self.engine.begin() as conn:
            await conn.execute(
                select(
                    func.pg_advisory_xact_lock(
                        func.hashtextextended(kind if kind == "product_index" else scope, 0)
                    )
                )
            )
            if key:
                previous = (
                    (
                        await conn.execute(
                            select(requests).where(requests.c.scope == scope, requests.c.key == key)
                        )
                    )
                    .mappings()
                    .first()
                )
                if previous:
                    if previous["request_hash"] not in (signature, previous_signature):
                        raise Conflict(
                            "Ключ уже использован с другой спецификацией или параметрами"
                        )
                    return previous["result_id"]
            if kind == "product_index":
                if await conn.scalar(
                    select(jobs.c.id).where(
                        jobs.c.kind == kind, jobs.c.status.in_(("running", "queued"))
                    )
                ):
                    raise Conflict("Задание индексации уже выполняется")
            await conn.execute(
                insert(jobs).values(
                    id=ident,
                    source_id=None,
                    kind=kind,
                    actor=owner,
                    parameters=parameters,
                    status="queued",
                    filename=filename,
                    progress={
                        "stage": "Чтение файла" if kind == "spec_pricing" else "Ожидает индексации",
                        "processed": 0,
                        "total": total,
                    },
                )
            )
            await conn.execute(insert(outbox).values(job_id=ident))
            if key:
                await conn.execute(
                    insert(requests).values(
                        scope=scope, key=key, request_hash=signature, result_id=ident
                    )
                )
            await log(conn, kind, owner, "queued", job_id=ident)
        return ident

    async def get(self, ident, owner, kind="spec_pricing"):
        async with self.engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        select(jobs).where(
                            jobs.c.id == ident, jobs.c.kind == kind, jobs.c.actor == owner
                        )
                    )
                )
                .mappings()
                .first()
            )
        if not row:
            raise NotFound("Задание не найдено")
        return dict(row)

    @asynccontextmanager
    async def locked(self, ident: UUID, owner: str) -> AsyncIterator[tuple]:
        """Сериализует решения для одного документа, включая работу разных процессов API."""
        async with self.engine.begin() as conn:
            stmt = (
                select(jobs)
                .where(jobs.c.id == ident, jobs.c.kind == "spec_pricing", jobs.c.actor == owner)
                .with_for_update()
            )
            job = (await conn.execute(stmt)).mappings().first()
            if not job:
                raise NotFound("Задание не найдено")
            yield dict(job), conn

    async def cancel(self, ident, owner):
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    update(jobs)
                    .where(
                        jobs.c.id == ident,
                        jobs.c.actor == owner,
                        jobs.c.kind == "spec_pricing",
                        jobs.c.status.in_(("queued", "running")),
                    )
                    .values(
                        status="cancelled",
                        lease_token=None,
                        lease_until=None,
                        finished_at=func.now(),
                    )
                    .returning(jobs.c.id)
                )
            ).first()
            if row:
                await log(conn, "spec_pricing", owner, "cancelled", job_id=ident)
        return await self.get(ident, owner)

    async def pulse(self, job, **values):
        async with self.engine.begin() as conn:
            await self.jobs.lock_active(conn, job)
            await conn.execute(
                update(jobs)
                .where(jobs.c.id == job["id"])
                .values(
                    progress=values,
                    updated_at=func.now(),
                    lease_until=func.now() + timedelta(seconds=self.jobs.timeout + 60),
                )
            )
        job["progress"] = values

    async def finish(self, job, summary):
        async with self.engine.begin() as conn:
            await self.jobs.finish(conn, job, summary=summary)

    async def pending_web(self):
        """Признак в задании позволяет продолжить прерванную проверку без обхода файлов."""
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    select(jobs.c.id, jobs.c.actor)
                    .where(
                        jobs.c.kind == "spec_pricing",
                        jobs.c.status == "succeeded",
                        jobs.c.progress["web_pending"].astext == "true",
                    )
                    .order_by(jobs.c.finished_at)
                    .limit(1)
                )
            ).first()
            return tuple(row) if row else None

    async def mark_web(self, conn, job, pending):
        await conn.execute(
            update(jobs)
            .where(jobs.c.id == job["id"])
            .values(progress={**job["progress"], "web_pending": pending})
        )

    async def latest_index(self, active=False):
        stmt = (
            select(jobs)
            .where(jobs.c.kind == "product_index")
            .order_by(jobs.c.created_at.desc())
            .limit(1)
        )
        if active:
            stmt = stmt.where(jobs.c.status.in_(("queued", "running")))
        async with self.engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().first()
            return dict(row) if row else None

    async def last_sync(self):
        async with self.engine.connect() as conn:
            return await conn.scalar(
                select(func.max(jobs.c.finished_at)).where(
                    jobs.c.kind == "product_index", jobs.c.status == "succeeded"
                )
            )

    async def release(self, job, *, retry=False):
        async with self.engine.begin() as conn:
            await self.jobs.lock_active(conn, job)
            await conn.execute(
                update(jobs)
                .where(jobs.c.id == job["id"])
                .values(
                    status="queued",
                    attempts=jobs.c.attempts if retry else 0,
                    lease_token=None,
                    lease_until=None,
                )
            )
            await conn.execute(
                update(outbox)
                .where(outbox.c.job_id == job["id"])
                .values(sent_at=None, created_at=func.now())
            )

    async def expired(self, cutoff):
        async with self.engine.connect() as conn:
            return list(
                await conn.scalars(
                    select(jobs.c.id)
                    .where(
                        jobs.c.kind == "spec_pricing",
                        jobs.c.finished_at < cutoff,
                        jobs.c.status.in_(("succeeded", "failed", "cancelled")),
                        jobs.c.parameters["expired"].astext.is_(None),
                    )
                    .limit(100)
                )
            )

    async def mark_expired(self, ident):
        async with self.engine.begin() as conn:
            await conn.execute(
                update(jobs)
                .where(jobs.c.id == ident)
                .values(parameters=jobs.c.parameters.concat({"expired": True}))
            )
