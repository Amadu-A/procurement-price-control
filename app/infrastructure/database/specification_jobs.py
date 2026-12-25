# app/infrastructure/database/specification_jobs.py
"""Идемпотентность, аренда и доступ владельца к фоновым заданиям без поставщика."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, insert, select, update

from app.domain.catalog import fingerprint
from app.infrastructure.database.jobs import Conflict, NotFound, log
from app.infrastructure.database.schema import jobs, outbox, requests


def compatible_request(
    original: dict, parameters: dict, filename: str, digest: str, signature: str
) -> bool:
    """Воспроизводит старый отпечаток по сохранённой политике, не изменяя исходное задание."""
    saved = {k: v for k, v in original.items() if k != "expired"}
    if fingerprint([filename, digest, saved]) != signature:
        return False
    if bool(saved.get("web")) != bool(parameters.get("web")):
        return False
    obsolete = {"articles", "names", "budget", "refresh", "web", "web_provider", "web_mode"}
    # У 1С политика первого запуска меняется на сервере, входной флаг остался прежним.
    if parameters.get("web_snapshot"):
        obsolete.add("web_snapshot")
    elif parameters.get("web") and (saved.get("web_mode") == "no_local_offers") != (
        parameters.get("web_mode") == "no_local_offers"
    ):
        return False
    if not parameters.get("web"):
        obsolete.update(("web_region", "web_mode"))
    elif "web_mode" not in saved:
        # В старом контракте режим missing и регион по умолчанию не сериализовались.
        saved["web_mode"] = "missing"
    if parameters.get("web") and "web_region" not in saved:
        saved["web_region"] = parameters["web_region"]
    return {k: v for k, v in saved.items() if k not in obsolete} == {
        k: v for k, v in parameters.items() if k not in obsolete
    }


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
        document_digest=None,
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
                    if previous["request_hash"] == signature:
                        return previous["result_id"]
                    prior = await conn.scalar(
                        select(jobs.c.parameters).where(jobs.c.id == previous["result_id"])
                    )
                    if not (
                        kind == "spec_pricing"
                        and document_digest
                        and prior
                        and compatible_request(
                            prior, parameters, filename, document_digest, previous["request_hash"]
                        )
                    ):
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

    async def cancel_web_job(self, conn, job):
        """Отмена под той же блокировкой, что и публикация последнего ответа."""
        await conn.execute(
            update(jobs)
            .where(jobs.c.id == job["id"])
            .values(
                status="cancelled",
                progress={**job["progress"], "web_pending": False, "stage": "Расчёт отменён"},
                finished_at=func.now(),
            )
        )
        await log(conn, "spec_pricing", job["actor"], "cancelled", job_id=job["id"])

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

    async def recent_extraction(self, key: str, hours: int) -> UUID | None:
        """Находим завершённое извлечение до штатной ротации документа."""
        async with self.engine.connect() as conn:
            return await conn.scalar(
                select(jobs.c.id)
                .where(
                    jobs.c.kind == "spec_pricing",
                    jobs.c.status == "succeeded",
                    jobs.c.finished_at > func.now() - timedelta(hours=hours),
                    jobs.c.parameters["expired"].astext.is_(None),
                    jobs.c.progress["caption_key"].astext == key,
                )
                .order_by(jobs.c.finished_at.desc())
                .limit(1)
            )

    @asynccontextmanager
    async def web_dispatch(self):
        """Один диспетчер на базу. Сессионная блокировка вне транзакции освобождается при разрыве."""
        async with self.engine.connect() as conn:
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            key = func.hashtext("procurement-price-control:kimi")
            acquired = await conn.scalar(select(func.pg_try_advisory_lock(key)))
            try:
                yield acquired
            finally:
                if acquired:
                    try:
                        await conn.scalar(select(func.pg_advisory_unlock(key)))
                    except BaseException:
                        await conn.invalidate()
                        raise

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
