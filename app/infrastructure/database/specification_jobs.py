# app/infrastructure/database/specification_jobs.py
"""Идемпотентность, аренда и доступ владельца к фоновым заданиям без поставщика."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import DateTime, case, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.catalog import fingerprint
from app.infrastructure.database.index_delivery import WRITER_LOCK
from app.infrastructure.database.jobs import Conflict, NotFound, log
from app.infrastructure.database.schema import jobs, outbox, requests

_INDEX_ACTIVE = (jobs.c.kind == "product_index") & jobs.c.status.in_(("queued", "running"))


async def _check_index_idle(conn: AsyncConnection) -> None:
    """Ручной откат занимает писателя без постановки задания в outbox."""
    key = func.hashtextextended(WRITER_LOCK, 0)
    if await conn.scalar(select(jobs.c.id).where(_INDEX_ACTIVE)) or not await conn.scalar(
        select(func.pg_try_advisory_xact_lock_shared(key))
    ):
        raise Conflict("Задание индексации уже выполняется")


async def _requeue_index(conn: AsyncConnection, ident: UUID, **values) -> None:
    """Вернуть прежнюю заявку в outbox под блокировкой задания в той же транзакции."""
    await conn.execute(
        update(jobs)
        .where(jobs.c.id == ident)
        .values(
            status="queued",
            updated_at=func.clock_timestamp(),
            lease_token=None,
            lease_until=None,
            **values,
        )
    )
    await conn.execute(
        pg_insert(outbox)
        .values(job_id=ident)
        .on_conflict_do_update(
            index_elements=[outbox.c.job_id],
            set_={"sent_at": None, "created_at": func.clock_timestamp()},
        )
    )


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
                await _check_index_idle(conn)
            await conn.execute(
                insert(jobs).values(
                    id=ident,
                    source_id=None,
                    kind=kind,
                    actor=owner,
                    parameters=parameters,
                    status="queued",
                    created_at=func.clock_timestamp() if kind == "product_index" else func.now(),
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

    async def resume_index(self, ident: UUID) -> UUID:
        """Возобновить только последнюю полную сборку с сохранённой позиции."""
        async with self.engine.begin() as conn:
            await conn.execute(
                select(func.pg_advisory_xact_lock(func.hashtextextended("product_index", 0)))
            )
            full = (jobs.c.kind == "product_index") & (jobs.c.parameters["mode"].astext == "full")
            row = (
                (await conn.execute(select(jobs).where(jobs.c.id == ident, full).with_for_update()))
                .mappings()
                .one_or_none()
            )
            if not row:
                raise NotFound("Полная сборка не найдена")
            if row["status"] in ("running", "queued"):
                return ident
            if row["status"] != "failed":
                raise Conflict("Возобновляется только прерванная сборка со статусом failed")
            await _check_index_idle(conn)
            if await conn.scalar(
                select(jobs.c.id).where(full, jobs.c.created_at > row["created_at"])
            ):
                raise Conflict("Уже зарегистрирована более новая полная сборка")
            p = dict(row["progress"])
            p.update(stage="Возобновление индексации", index_resumes=p.get("index_resumes", 0) + 1)
            if row["error"]:
                p.update(
                    last_index_error=row["error"],
                    last_index_error_at=(row["finished_at"] or row["updated_at"]).isoformat(),
                )
            await _requeue_index(
                conn, ident, attempts=0, retry_at=None, finished_at=None, error=None, progress=p
            )
            await log(conn, "product_index", row["actor"], "resumed", job_id=ident)
            return ident

    async def index_error(self, job: dict, error: str, *, retryable: bool) -> None:
        """Пауза не удерживает потребителя. Сохраняем именно подтверждённый курсор из БД."""
        async with self.engine.begin() as conn:
            await self.jobs.lock_active(conn, job)
            p, attempts, now = (
                await conn.execute(
                    select(jobs.c.progress, jobs.c.attempts, func.clock_timestamp()).where(
                        jobs.c.id == job["id"]
                    )
                )
            ).one()
            p.update(last_index_error=error, last_index_error_at=now.isoformat())
            if retryable and attempts < 3:
                retry_at = now + timedelta(seconds=2**attempts)
                p.update(
                    stage="Повтор индексации после ошибки",
                    index_retries=p.get("index_retries", 0) + 1,
                    last_index_retry_at=retry_at.isoformat(),
                )
                await _requeue_index(conn, job["id"], retry_at=retry_at, progress=p)
                await log(
                    conn,
                    "product_index",
                    job["actor"],
                    "retry",
                    job_id=job["id"],
                    details={"error": error, "retry_at": retry_at.isoformat()},
                )
            else:
                p["stage"] = "Индексация прервана"
                await conn.execute(update(jobs).where(jobs.c.id == job["id"]).values(progress=p))
                await self.jobs.finish(conn, job, error=error)

    async def latest_index(self, active=False):
        stmt = (
            select(jobs)
            .where(jobs.c.kind == "product_index")
            .order_by(_INDEX_ACTIVE.desc(), jobs.c.updated_at.desc(), jobs.c.created_at.desc())
            .limit(1)
        )
        if active:
            stmt = stmt.where(jobs.c.status.in_(("queued", "running")))
        async with self.engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().first()
            return dict(row) if row else None

    async def last_sync(self, target: str | None) -> datetime | None:
        if not target:
            return None
        async with self.engine.connect() as conn:
            return await conn.scalar(
                select(func.max(jobs.c.finished_at)).where(
                    jobs.c.kind == "product_index",
                    jobs.c.status == "succeeded",
                    jobs.c.parameters["mode"].astext.in_(("full", "sync")),
                    jobs.c.progress["collection"].astext == target,
                )
            )

    async def last_index_error(self) -> str | None:
        error = func.coalesce(jobs.c.error, jobs.c.progress["last_index_error"].astext)
        moment = case(
            (jobs.c.error.is_not(None), jobs.c.finished_at),
            else_=jobs.c.progress["last_index_error_at"].astext.cast(DateTime(timezone=True)),
        )
        async with self.engine.connect() as conn:
            return await conn.scalar(
                select(error)
                .where(jobs.c.kind == "product_index", error.is_not(None))
                .order_by(moment.desc().nulls_last(), jobs.c.updated_at.desc())
                .limit(1)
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
