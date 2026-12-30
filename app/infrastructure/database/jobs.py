# app/infrastructure/database/jobs.py
"""Транзакционные задания, восстановление аренды и журнал."""

import re
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import DateTime, delete, func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.domain import cnp, kipa, ldrf
from app.domain.catalog import fingerprint
from app.domain.source_schedule import (
    PETROVICH,
    activates_weekly,
    current_listing,
    listing_parameters,
    next_check,
    retry_time,
)
from app.domain.xlsx_profile import KPSR_PROFILE
from app.infrastructure.database.active_offers import active_offer
from app.infrastructure.database.schema import (
    jobs,
    listing_pages,
    offers,
    operations,
    outbox,
    price_lists,
    products,
    requests,
    sources,
    suppliers,
)

LISTING_LEASE = timedelta(seconds=120)
LDRF_COOLDOWN = timedelta(seconds=13)
LDRF_LEASE = timedelta(hours=1)


class Conflict(ValueError):
    """Операция конфликтует с текущим состоянием."""


class NotFound(LookupError):
    """Запись не существует."""


def now() -> datetime:
    return datetime.now(UTC)


def _ldrf_source(source) -> bool:
    return bool(
        source
        and (
            source.get("adapter") == "ldrf"
            or source.get("code") == ldrf.CODE
            or source.get("url") == ldrf.URL
            or (source.get("config") or {}).get("parser") == "ldrf"
        )
    )


def _ldrf_local(parameters: dict) -> bool:
    return "ldrf_snapshot" in parameters or "ldrf_rollback" in parameters


def _snapshot_time(snapshot: dict) -> datetime:
    """В задание передаётся только описание полного ответа без заголовков и путей."""
    try:
        end = datetime.fromisoformat(snapshot["end"])
        if (
            set(snapshot) == {"sha256", "size", "seconds", "http", "end"}
            and snapshot["http"] == 200
            and snapshot["size"] > 0
            and snapshot["seconds"] >= 0
            and re.fullmatch("[0-9a-f]{64}", snapshot["sha256"])
            and end.tzinfo is not None
        ):
            return end.astimezone(UTC)
    except (ValueError, KeyError, TypeError):
        pass
    raise Conflict("Не подтверждены реквизиты полного ответа ТД ЛД")


def _ldrf_replay(job) -> bool:
    """Решение оператора не является новым обращением к поставщику."""
    params = job.get("parameters") or {}
    return bool(params.get("ldrf_approved") or params.get("ldrf_rollback"))


async def _check_ldrf(conn: AsyncConnection, source, job) -> None:
    """Запрещает смену владельца, адаптера и параметров после постановки задания."""
    if not (
        source["adapter"] == "ldrf"
        and source["code"] == ldrf.CODE
        and source["kind"] == "xlsx"
        and source["url"] == ldrf.URL
        and source["full_catalog"]
        and source["enabled"]
        and source["config"].get("parser") == "ldrf"
        and not source["config"].get("listing")
        and not source["auth_required"]
        and not source["auth_credentials_encrypted"]
        and source["id"] == job["source_id"]
        and source["revision"] == job["parameters"].get("ldrf_revision")
        and job["kind"] == "refresh"
        and not job["filename"]
        and not job["offer_id"]
        and not job["parameters"].get("listing")
        and await conn.scalar(
            select(suppliers.c.id).where(
                suppliers.c.id == source["supplier_id"],
                suppliers.c.inn == ldrf.INN,
                suppliers.c.kpp == ldrf.KPP,
                suppliers.c.archived_at.is_(None),
            )
        )
    ):
        raise Conflict("Задание ТД ЛД не соответствует действующей ревизии источника")


async def _ldrf_deadline(conn: AsyncConnection, source_id: UUID) -> datetime | None:
    """Пауза относится к поставщику и сохраняется после завершения предыдущих заданий."""
    return await conn.scalar(
        select(
            func.max(jobs.c.progress["ldrf_not_before"].astext.cast(DateTime(timezone=True)))
        ).where(jobs.c.source_id == source_id)
    )


async def log(connection: AsyncConnection, action: str, actor: str, result: str, **data) -> None:
    await connection.execute(
        insert(operations).values(
            action=action,
            actor=actor,
            result=result,
            details=data.pop("details", {}),
            **data,
        )
    )


async def petrovich_ready(
    conn: AsyncConnection, source_id: UUID, *, scheduled: bool = False
) -> bool:
    """Под блокировкой источника исключаем гонку с выпуском и старт раньше срока сайта."""
    key = func.hashtextextended("procurement:listing:deployment:petrovich", 0)
    if not await conn.scalar(select(func.pg_try_advisory_xact_lock_shared(key))):
        if scheduled:
            return False
        raise Conflict("Обновляется служба каталога. Дождитесь окончания развёртывания")
    if await conn.scalar(
        select(jobs.c.id).where(jobs.c.source_id == source_id, jobs.c.retry_at > now()).limit(1)
    ):
        if scheduled:
            return False
        raise Conflict("Срок ожидания поставщика ещё не истёк")
    return True


class JobRepository:
    def __init__(self, engine: AsyncEngine, timeout: int, vi_timeout: int, timezone: str) -> None:
        self.registry = None
        self.timezone = timezone
        self.engine = engine
        self.timeout = timeout
        self.vi_timeout = vi_timeout or timeout

    async def enqueue(
        self,
        source_id: UUID,
        actor: str,
        *,
        job_id: UUID | None = None,
        filename: str | None = None,
        offer_id: UUID | None = None,
        bootstrap: bool = False,
        received_at: datetime | None = None,
        request_sha256: str | None = None,
        idempotency_key: str | None = None,
    ) -> UUID | None:
        async with self.engine.begin() as conn:
            source = (
                (
                    await conn.execute(
                        select(sources).where(sources.c.id == source_id).with_for_update(),
                    )
                )
                .mappings()
                .one_or_none()
            )
            if not source:
                raise NotFound("Источник не найден")
            if kipa.matches(source) and (bootstrap or (idempotency_key or "").startswith("spec-")):
                raise Conflict("КИПА обновляется из карточки поставщика или по расписанию")
            if source["adapter"] in {"ridan", "metallservis"} and (
                actor != "operator"
                or bootstrap
                or filename is not None
                or offer_id is not None
                or (idempotency_key or "").startswith("spec-")
            ):
                name = "Ридан" if source["adapter"] == "ridan" else "МЕТАЛЛСЕРВИС"
                raise Conflict(f"У {name} доступно только общее обновление из карточки поставщика")
            if source["adapter"] == "cnp" and (
                source["code"] != cnp.RETAIL
                or actor != "operator"
                or bootstrap
                or filename is not None
                or offer_id is not None
                or (idempotency_key or "").startswith("spec-")
            ):
                raise Conflict("Для CNP доступна только общая проверка двух серий из карточки")
            if _ldrf_source(source) and (
                actor != "operator"
                or bootstrap
                or filename is not None
                or offer_id is not None
                or (idempotency_key or "").startswith("spec-")
            ):
                raise Conflict("У ТД ЛД доступно только обновление прайса целиком из карточки")
            if source["adapter"] == PETROVICH:
                if bootstrap or actor != "operator" or (idempotency_key or "").startswith("spec-"):
                    raise Conflict("Обход каталога запускается оператором на странице поставщика")
                if not source["config"].get("parser_version"):
                    raise Conflict("Дождитесь регистрации обновлённого профиля каталога")
            if offer_id is not None:
                if source["kind"] != "openapi" or not await conn.scalar(
                    select(offers.c.id)
                    .join(products, products.c.id == offers.c.product_id)
                    .join(sources, sources.c.id == offers.c.source_id)
                    .join(suppliers, suppliers.c.id == offers.c.supplier_id)
                    .where(
                        active_offer(),
                        offers.c.id == offer_id,
                        offers.c.source_id == source_id,
                        offers.c.sku == offers.c.source_item_key,
                    )
                ):
                    raise Conflict("Обновление цены доступно для действующего SKU OpenAPI")
            scope = f"offer_quote:{offer_id}" if offer_id else f"price_import:{source_id}"
            signature = fingerprint([actor, filename, request_sha256, received_at])
            if idempotency_key:
                previous = (
                    (
                        await conn.execute(
                            select(requests).where(
                                requests.c.scope == scope,
                                requests.c.key == idempotency_key,
                            )
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if previous:
                    if previous["request_hash"] != signature:
                        raise Conflict("Ключ идемпотентности уже использован с другим запросом")
                    return previous["result_id"]
            if not filename and (not source["enabled"] or not source["url"]):
                raise Conflict("Обновление для источника не подключено")
            if filename and source["kind"] != "xlsx":
                raise Conflict("Загрузить файл можно только для XLSX-источника")
            if (
                filename
                and filename.lower().endswith(".xlsm")
                and source["config"].get("parser") != KPSR_PROFILE
            ):
                raise Conflict("Для XLSM выберите источник с профилем КПСР")
            if bootstrap and await conn.scalar(
                select(price_lists.c.id)
                .where(
                    price_lists.c.source_id == source_id,
                )
                .limit(1)
            ):
                return None
            active = (
                await conn.execute(
                    select(jobs.c.id, jobs.c.offer_id).where(
                        jobs.c.source_id == source_id,
                        jobs.c.status.in_(("queued", "running")),
                    )
                )
            ).one_or_none()
            if active:
                if active.offer_id != offer_id:
                    raise Conflict("У источника уже выполняется другое задание")
                active = active.id
                if filename:
                    raise Conflict(f"Источник уже обрабатывается, задание {active}")
                if idempotency_key:
                    await conn.execute(
                        insert(requests).values(
                            scope=scope,
                            key=idempotency_key,
                            request_hash=signature,
                            result_id=active,
                        )
                    )
                return active
            if source["adapter"] == PETROVICH:
                await petrovich_ready(conn, source_id)
            if _ldrf_source(source):
                pause = await _ldrf_deadline(conn, source_id)
                if pause and pause > now():
                    raise Conflict(f"Повторный экспорт ТД ЛД доступен с {pause.isoformat()}")
            ident = job_id or uuid4()
            if (
                (
                    source["config"].get("listing")
                    or _ldrf_source(source)
                    or (kipa.matches(source) and not filename)
                    or source["adapter"] in {"cnp", "ridan", "metallservis"}
                )
                and source["next_refresh_at"]
                and source["next_refresh_at"] <= now()
            ):
                await conn.execute(
                    update(sources)
                    .where(sources.c.id == source_id)
                    .values(next_refresh_at=next_check(source, now(), self.timezone))
                )
            await self.queue_job(
                conn,
                ident,
                source_id,
                actor,
                filename,
                received_at,
                request_sha256,
                offer_id,
                source,
            )
            if idempotency_key:
                await conn.execute(
                    insert(requests).values(
                        scope=scope,
                        key=idempotency_key,
                        request_hash=signature,
                        result_id=ident,
                    )
                )
            return ident

    def registry_restriction(self, source) -> str:
        if source["config"].get("listing_mode") != "registry":
            return ""
        if self.registry is None:
            return "Обработчик реестра не подключён"
        return self.registry.restriction()

    async def queue_job(
        self,
        conn,
        ident,
        source_id,
        actor,
        filename=None,
        received_at=None,
        request_sha256=None,
        offer_id=None,
        source=None,
        *,
        ldrf_snapshot: dict | None = None,
    ):
        params = {}
        retry = None
        if source is None:
            source = (
                (
                    await conn.execute(
                        select(sources).where(sources.c.id == source_id).with_for_update()
                    )
                )
                .mappings()
                .one()
            )
        if source["adapter"] == "cnp":
            if source["code"] not in cnp.TITLES or (source["code"] == cnp.SPARES) != (
                actor == "cnp-cycle"
            ):
                raise Conflict("Неверная серия обновления CNP")
            params.update(cnp_code=source["code"], retry_revision=source["revision"])
        if kipa.matches(source) and not offer_id:
            params.update(kipa_revision=source["revision"], retry_revision=source["revision"])
        if source["adapter"] == "metallservis":
            params.update(
                metallservis_revision=source["revision"], retry_revision=source["revision"]
            )
        if source["adapter"] == "ridan":
            params.update(ridan_revision=source["revision"], retry_revision=source["revision"])
        if _ldrf_source(source):
            if filename is not None or offer_id is not None or source["id"] != source_id:
                raise Conflict("У ТД ЛД доступно только обновление прайса целиком")
            params["ldrf_revision"] = source["revision"]
            if ldrf_snapshot is not None:
                _snapshot_time(ldrf_snapshot)
                params["ldrf_snapshot"] = ldrf_snapshot
        elif ldrf_snapshot is not None:
            raise Conflict("Сохранённый снимок ТД ЛД не относится к этому источнику")
        elif source["config"].get("listing"):
            params = listing_parameters(source)
            if source["adapter"] == PETROVICH and not current_listing(
                source, {"parameters": params, "actor": actor}
            ):
                raise Conflict("Расписание ожидает первой полной ручной загрузки")
            retry = await conn.scalar(
                select(func.max(jobs.c.retry_at)).where(
                    jobs.c.source_id == source_id, jobs.c.retry_at > now()
                )
            )
        progress = (
            {"stage": "Ожидание срока поставщика", "retry_at": retry.isoformat()}
            if retry
            else {"stage": "Ожидает обработки"}
        )
        if actor == "bootstrap" and ldrf_snapshot is not None:
            end = _snapshot_time(ldrf_snapshot)
            progress["ldrf_not_before"] = (end + LDRF_COOLDOWN).isoformat()
        if source and source["adapter"] == PETROVICH:
            if params.get("coverage") == "registry":
                progress.update(coverage="registry", city_code="msk", completed=0, pages=0)
            progress.update(
                region=source["config"]["price_region"],
                categories=source["config"]["registry"]["categories"],
            )
        await conn.execute(
            insert(jobs).values(
                parameters=params,
                retry_at=retry,
                id=ident,
                source_id=source_id,
                actor=actor,
                filename=filename,
                kind="offer_quote" if offer_id else "upload" if filename else "refresh",
                offer_id=offer_id,
                status="queued",
                received_at=received_at,
                request_sha256=request_sha256,
                progress=progress,
            )
        )
        if params.get("coverage") == "registry":
            if reason := self.registry_restriction(source):
                raise Conflict(reason)
            ids = self.registry.plan(source)
            await conn.execute(
                insert(listing_pages).values(
                    job_id=ident,
                    category="@plan",
                    number=1,
                    records=ids,
                    checkpoint={**params, "state": "plan", "observed_at": now().isoformat()},
                )
            )
        await conn.execute(insert(outbox).values(job_id=ident))
        await log(
            conn,
            "offer_quote" if offer_id else "price_import",
            actor,
            "queued",
            job_id=ident,
            source_id=source_id,
        )

    @staticmethod
    async def _retry_failed_pages(conn: AsyncConnection, ident: UUID) -> None:
        await conn.execute(
            delete(listing_pages).where(
                listing_pages.c.job_id == ident,
                listing_pages.c.checkpoint["state"].astext == "error",
            )
        )

    async def resume_listing(self, conn: AsyncConnection, last, actor: str) -> None:
        """Под блокировкой источника возобновляет тот же обход и сохраняет успешные страницы."""
        ident = last["id"]
        await self._retry_failed_pages(conn, ident)
        delayed = last["retry_at"] and last["retry_at"] > now()
        progress = dict(last["progress"])
        for key in (
            "blocked",
            "error",
            "http_status",
            "reason",
            "retry_at",
            "next_refresh_at",
            "supplier_retry_at",
            "access_denied",
            "retry_after_kind",
            "response_id",
            "observed_at",
        ):
            progress.pop(key, None)
        progress["stage"] = "Продолжение обхода"
        if delayed:
            progress.update(
                stage="Ожидание срока поставщика", retry_at=last["retry_at"].isoformat()
            )
        await conn.execute(
            update(jobs)
            .where(jobs.c.id == ident)
            .values(
                status="queued",
                attempts=0,
                retry_at=last["retry_at"] if delayed else None,
                finished_at=None,
                error=None,
                progress=progress,
                updated_at=func.now(),
            )
        )
        await conn.execute(update(outbox).where(outbox.c.job_id == ident).values(sent_at=None))
        await log(
            conn, "listing_resume", actor, "succeeded", job_id=ident, source_id=last["source_id"]
        )

    async def _schedule_listing(self, conn: AsyncConnection, source, moment: datetime) -> datetime:
        """У Петровича новый срок всегда начинает отдельный снимок текущей недели."""
        last = (
            (
                await conn.execute(
                    select(jobs)
                    .where(jobs.c.source_id == source["id"])
                    .order_by(jobs.c.created_at.desc())
                    .limit(1)
                    .with_for_update()
                )
            )
            .mappings()
            .one_or_none()
        )
        if (
            last
            and source["adapter"] != PETROVICH
            and last["status"] == "failed"
            and last["parameters"].get("listing")
            and last["parameters"].get("retry_revision") == source["revision"]
            and last["progress"].get("blocked")
        ):
            await self.resume_listing(conn, last, "scheduler")
            return max(moment, last["retry_at"] or moment)
        await self.queue_job(conn, uuid4(), source["id"], "scheduler", source=source)
        return moment

    async def schedule_due(self) -> int:
        moment = now()
        active = (
            select(jobs.c.id)
            .where(jobs.c.source_id == sources.c.id, jobs.c.status.in_(("queued", "running")))
            .exists()
        )
        async with self.engine.begin() as conn:
            due = (
                (
                    await conn.execute(
                        select(sources)
                        .where(
                            sources.c.next_refresh_at <= moment,
                            sources.c.enabled,
                            ~active,
                            (sources.c.adapter != PETROVICH)
                            | sources.c.config.contains({"listing_activated": True}),
                        )
                        .order_by(sources.c.next_refresh_at)
                        .limit(10)
                        .with_for_update(skip_locked=True)
                    )
                )
                .mappings()
                .all()
            )
            queued = 0
            for source in due:
                ident = source["id"]
                if await conn.scalar(
                    select(jobs.c.id).where(
                        jobs.c.source_id == ident, jobs.c.status.in_(("queued", "running"))
                    )
                ):
                    continue
                if self.registry_restriction(source):
                    continue
                if source["adapter"] == PETROVICH and not await petrovich_ready(
                    conn, ident, scheduled=True
                ):
                    continue
                if _ldrf_source(source):
                    pause = await _ldrf_deadline(conn, ident)
                    if pause and pause > moment:
                        continue
                slot = moment
                if source["config"].get("listing"):
                    slot = await self._schedule_listing(conn, source, moment)
                else:
                    await self.queue_job(conn, uuid4(), ident, "scheduler", source=source)
                await conn.execute(
                    update(sources)
                    .where(sources.c.id == ident)
                    .values(next_refresh_at=next_check(source, slot, self.timezone))
                )
                queued += 1
            return queued

    @staticmethod
    async def discard_obsolete_listing(conn: AsyncConnection, source, job) -> bool:
        """Проверка после захвата строки источника. Действующую аренду не отзываем."""
        if source["adapter"] != PETROVICH or current_listing(source, job):
            return False
        error = "Устаревшее задание каталога. Требуется новый запуск оператором"
        await conn.execute(
            update(jobs)
            .where(jobs.c.id == job["id"])
            .values(
                status="failed",
                error=error,
                finished_at=func.clock_timestamp(),
                lease_token=None,
                lease_until=None,
                updated_at=func.clock_timestamp(),
                progress={**job["progress"], "stage": "Обход не запускался", "error": error},
            )
        )
        await conn.execute(
            update(outbox).where(outbox.c.job_id == job["id"]).values(sent_at=func.now())
        )
        await log(
            conn,
            "price_import",
            job["actor"],
            "failed",
            job_id=job["id"],
            source_id=job["source_id"],
            details={"error": error},
        )
        return True

    async def claim(self, job_id: UUID) -> tuple[dict, dict] | None:
        token = uuid4()
        async with self.engine.begin() as conn:
            queued = (
                await conn.execute(
                    select(jobs.c.source_id, jobs.c.parameters["ldrf_revision"].astext).where(
                        jobs.c.id == job_id, jobs.c.status == "queued"
                    )
                )
            ).one_or_none()
            if queued is None:
                return None
            source_id, ldrf_revision = queued
            source = None
            if source_id is not None:
                source = (
                    (
                        await conn.execute(
                            select(sources).where(sources.c.id == source_id).with_for_update()
                        )
                    )
                    .mappings()
                    .one()
                )
            kind = source["kind"] if source else None
            protected = ldrf_revision is not None or _ldrf_source(source)
            if (
                not protected
                and kind == "openapi"
                and await conn.scalar(
                    text("""SELECT true FROM vi_cycles WHERE source_id=:sid
                     AND status='running' AND token IS NOT NULL AND lease_until>now()"""),
                    dict(sid=source_id),
                )
            ):
                # Выданная страница завершается с тем же XML. Новую аренду
                # блокирует поставленное в очередь обновление.
                await conn.execute(
                    update(jobs)
                    .where(jobs.c.id == job_id, jobs.c.status == "queued")
                    .values(retry_at=func.now() + text("interval '2 seconds'"))
                )
                await conn.execute(
                    update(outbox).where(outbox.c.job_id == job_id).values(sent_at=None)
                )
                return None
            listing = False
            if not protected and kind == "web":
                pending = (
                    (
                        await conn.execute(
                            select(jobs)
                            .where(jobs.c.id == job_id, jobs.c.status == "queued")
                            .with_for_update()
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if not pending or await self.discard_obsolete_listing(conn, source, pending):
                    return None
                listing = pending["parameters"].get("listing")
            timeout = self.vi_timeout if kind == "openapi" else self.timeout
            lease = timedelta(seconds=timeout + 60)
            if protected:
                lease = max(lease, LDRF_LEASE)
            job = (
                (
                    await conn.execute(
                        update(jobs)
                        .where(
                            jobs.c.id == job_id,
                            jobs.c.kind != "catalog_enrich",
                            jobs.c.status == "queued",
                            jobs.c.retry_at.is_(None) | (jobs.c.retry_at <= func.now()),
                        )
                        .values(
                            status="running",
                            retry_at=None,
                            attempts=jobs.c.attempts + 1,
                            started_at=func.coalesce(jobs.c.started_at, func.now()),
                            updated_at=func.clock_timestamp(),
                            lease_until=func.clock_timestamp() + LISTING_LEASE
                            if listing
                            else now() + lease,
                            lease_token=token,
                        )
                        .returning(jobs)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if not job:
                return None
            if source_id is None:
                return dict(job), {}
            if protected:
                try:
                    await _check_ldrf(conn, source, job)
                except Conflict as exc:
                    await self.finish(conn, dict(job), error=str(exc))
                    return None
            if (
                job["kind"] != "offer_quote"
                and not _ldrf_replay(job)
                and (not protected or job["attempts"] == 1)
            ):
                await conn.execute(
                    update(sources)
                    .where(sources.c.id == source_id)
                    .values(last_attempt_at=func.clock_timestamp())
                )
            source = (
                (
                    await conn.execute(
                        select(sources).where(sources.c.id == job["source_id"]),
                    )
                )
                .mappings()
                .one()
            )
            return dict(job), dict(source)

    async def progress(self, job: dict, **values) -> None:
        protected = bool(
            {"ldrf_revision", "ridan_revision", "metallservis_revision", "kipa_revision"}
            & job.get("parameters", {}).keys()
        )
        if protected:
            values.pop("ldrf_attempted_at", None)
            values.pop("ldrf_not_before", None)
        renewal = timedelta(seconds=self.timeout + 60)
        if protected:
            renewal = max(renewal, LDRF_LEASE)
        async with self.engine.begin() as conn:
            result = await conn.execute(
                update(jobs)
                .where(
                    jobs.c.id == job["id"],
                    jobs.c.lease_token == job["lease_token"],
                    jobs.c.lease_until > func.clock_timestamp() if protected else True,
                )
                .values(
                    progress=jobs.c.progress.concat(values) if protected else values,
                    updated_at=func.now(),
                    lease_until=now() + renewal
                    if protected or not job["source_id"]
                    else jobs.c.lease_until,
                )
            )
            if protected and result.rowcount != 1:
                raise Conflict("Аренда задания истекла")

    async def get(self, job_id: UUID) -> dict:
        async with self.engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        select(
                            jobs.c.id,
                            jobs.c.source_id,
                            jobs.c.filename,
                            jobs.c.status,
                            jobs.c.error,
                            jobs.c.progress,
                            jobs.c.created_at,
                            jobs.c.started_at,
                            jobs.c.updated_at,
                            jobs.c.finished_at,
                        ).where(jobs.c.id == job_id, jobs.c.source_id.is_not(None))
                    )
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            raise NotFound("Задание не найдено")
        return dict(row)

    async def lock_active(self, conn: AsyncConnection, job: dict) -> None:
        query = (
            select(jobs.c.id)
            .where(
                jobs.c.id == job["id"],
                jobs.c.status == "running",
                jobs.c.lease_token == job["lease_token"],
            )
            .with_for_update()
        )
        if (
            job.get("parameters", {}).get("listing")
            or {
                "ldrf_revision",
                "cnp_code",
                "ridan_revision",
                "metallservis_revision",
                "kipa_revision",
            }
            & job.get("parameters", {}).keys()
        ):
            query = query.where(jobs.c.lease_until > func.clock_timestamp())
        active = await conn.scalar(query)
        if active is None:
            raise Conflict("Аренда задания истекла")

    @staticmethod
    async def lock_source(conn: AsyncConnection, source_id: UUID) -> int | None:
        return await conn.scalar(
            select(sources.c.revision)
            .where(
                sources.c.id == source_id,
            )
            .with_for_update()
        )

    async def _lock_ldrf(self, conn: AsyncConnection, job: dict, source: dict) -> dict:
        """Порядок блокировок во всех путях один и тот же — источник, затем задание."""
        current = (
            (
                await conn.execute(
                    select(sources).where(sources.c.id == job["source_id"]).with_for_update()
                )
            )
            .mappings()
            .one()
        )
        await self.lock_active(conn, job)
        row = (await conn.execute(select(jobs).where(jobs.c.id == job["id"]))).mappings().one()
        if (
            source["id"] != current["id"]
            or source["revision"] != current["revision"]
            or source["url"] != ldrf.URL
            or source["adapter"] != "ldrf"
            or source["supplier_id"] != current["supplier_id"]
            or row["parameters"].get("ldrf_revision") != job["parameters"].get("ldrf_revision")
        ):
            raise Conflict("Задание ТД ЛД относится к другой ревизии источника")
        await _check_ldrf(conn, current, row)
        return dict(row)

    async def begin_ldrf(self, job: dict, source: dict) -> None:
        """Фиксирует единственную попытку до выхода в сеть. Сбой после фиксации не даёт повтор."""
        async with self.engine.begin() as conn:
            row = await self._lock_ldrf(conn, job, source)
            if _ldrf_local(row["parameters"]) or "ldrf_attempted_at" in row["progress"]:
                raise Conflict("Повторный запрос по этому заданию ТД ЛД запрещён")
            pause = await _ldrf_deadline(conn, source["id"])
            moment = now()
            if pause and pause > moment:
                raise Conflict(f"Повторный экспорт ТД ЛД доступен с {pause.isoformat()}")
            await conn.execute(
                update(jobs)
                .where(jobs.c.id == job["id"])
                .values(
                    progress=jobs.c.progress.concat(
                        {
                            "ldrf_attempted_at": moment.isoformat(),
                            "ldrf_not_before": (moment + LDRF_COOLDOWN).isoformat(),
                        }
                    ),
                    updated_at=func.clock_timestamp(),
                )
            )

    async def fail_ldrf(self, job: dict, source: dict, retry_after: float) -> None:
        """Пауза 429 действует и для нового задания, повтор этого запроса не назначается."""
        async with self.engine.begin() as conn:
            row = await self._lock_ldrf(conn, job, source)
            if "ldrf_attempted_at" not in row["progress"]:
                raise Conflict("Попытка запроса ТД ЛД не зарегистрирована")
            try:
                pause = now() + timedelta(seconds=max(0.0, retry_after))
            except OverflowError:
                pause = datetime.max.replace(tzinfo=UTC)
            pause = max(pause, datetime.fromisoformat(row["progress"]["ldrf_not_before"]))
            await conn.execute(
                update(jobs)
                .where(jobs.c.id == job["id"])
                .values(
                    progress=jobs.c.progress.concat({"ldrf_not_before": pause.isoformat()}),
                    updated_at=func.clock_timestamp(),
                )
            )

    async def save_ldrf_snapshot(self, job: dict, source: dict, snapshot: dict) -> None:
        """После получения целого файла повторная аренда позволяет только его локальный разбор."""
        _snapshot_time(snapshot)
        async with self.engine.begin() as conn:
            row = await self._lock_ldrf(conn, job, source)
            if (
                not snapshot
                or _ldrf_local(row["parameters"])
                or "ldrf_attempted_at" not in row["progress"]
            ):
                raise Conflict("Нельзя подменить снимок ТД ЛД")
            await conn.execute(
                update(jobs)
                .where(jobs.c.id == job["id"])
                .values(
                    parameters=jobs.c.parameters.concat({"ldrf_snapshot": snapshot}),
                    updated_at=func.clock_timestamp(),
                )
            )

    async def defer_refresh(self, job: dict, revision: int, error: str, retry_after: float) -> bool:
        """Сохраняет то же задание и блокировку источника, освобождая worker до повтора."""
        if "ldrf_revision" in job.get("parameters", {}):
            return False
        deadline = retry_time(job["attempts"], now(), retry_after)
        if deadline is None:
            return False
        async with self.engine.begin() as conn:
            await self.lock_source(conn, job["source_id"])
            await self.lock_active(conn, job)
            progress = {
                "stage": f"Ожидание повтора {job['attempts']} из 2",
                "retry_at": deadline.isoformat(),
                "reason": error,
            }
            await conn.execute(
                update(jobs)
                .where(jobs.c.id == job["id"])
                .values(
                    status="queued",
                    retry_at=deadline,
                    parameters={**job["parameters"], "retry_revision": revision},
                    lease_token=None,
                    lease_until=None,
                    updated_at=func.now(),
                    progress=jobs.c.progress.concat(progress)
                    if job["parameters"].get("listing")
                    else progress,
                )
            )
            await conn.execute(
                update(sources).where(sources.c.id == job["source_id"]).values(last_error=error)
            )
            await conn.execute(
                update(outbox).where(outbox.c.job_id == job["id"]).values(sent_at=None)
            )
            await log(
                conn,
                "price_import",
                job["actor"],
                "retry",
                job_id=job["id"],
                source_id=job["source_id"],
                details={"error": error, "retry_at": deadline.isoformat()},
            )
        return True

    async def _listing_report(self, conn: AsyncConnection, job, summary, error) -> dict:
        source = (
            (await conn.execute(select(sources).where(sources.c.id == job["source_id"])))
            .mappings()
            .one()
        )
        scheduled = source["next_refresh_at"]
        moment = now()
        if not error and summary and activates_weekly(source, job, summary):
            calendar = dict(source, refresh_interval_hours=168)
            scheduled = next_check(calendar, moment, self.timezone)
            await conn.execute(
                update(sources)
                .where(sources.c.id == source["id"])
                .values(
                    refresh_interval_hours=168,
                    next_refresh_at=scheduled,
                    config={**source["config"], "listing_activated": True},
                )
            )
        elif scheduled and scheduled <= moment and (source["adapter"] != PETROVICH or error):
            # После отказа не инициируем немедленный повтор из-за старого срока.
            scheduled = next_check(source, moment, self.timezone)
            await conn.execute(
                update(sources)
                .where(sources.c.id == job["source_id"])
                .values(next_refresh_at=scheduled)
            )
        report = dict(summary or {})
        if error:
            details, retry_at = (
                await conn.execute(
                    select(jobs.c.progress, jobs.c.retry_at).where(jobs.c.id == job["id"])
                )
            ).one()
            report.update(details, error=error)
            if scheduled and retry_at and source["adapter"] != PETROVICH:
                scheduled = max(scheduled, retry_at)
        report["next_refresh_at"] = scheduled.isoformat() if scheduled else None
        return report

    async def finish(
        self,
        conn: AsyncConnection,
        job: dict,
        *,
        summary: dict | None = None,
        error: str | None = None,
    ) -> None:
        if job["source_id"]:
            revision = await self.lock_source(conn, job["source_id"])
            if "ldrf_revision" in job.get("parameters", {}):
                if not error:
                    if revision != job["parameters"]["ldrf_revision"]:
                        raise Conflict("Ревизия источника ТД ЛД изменилась во время импорта")
                    await self.lock_active(conn, job)
                    progress = await conn.scalar(
                        select(jobs.c.progress).where(jobs.c.id == job["id"])
                    )
                    summary = {
                        **(summary or {}),
                        **{
                            key: progress[key]
                            for key in ("ldrf_attempted_at", "ldrf_not_before")
                            if key in progress
                        },
                    }
                # Ручная обработка могла начаться до календарного слота и закончиться после.
                source = (
                    (await conn.execute(select(sources).where(sources.c.id == job["source_id"])))
                    .mappings()
                    .one()
                )
                moment = now()
                if (
                    revision == job["parameters"]["ldrf_revision"]
                    and source["adapter"] == "ldrf"
                    and not _ldrf_replay(job)
                    and source["next_refresh_at"]
                    and source["next_refresh_at"] <= moment
                ):
                    await conn.execute(
                        update(sources)
                        .where(sources.c.id == source["id"])
                        .values(next_refresh_at=next_check(source, moment, self.timezone))
                    )
        if "cnp_code" in (job.get("parameters") or {}):
            from app.infrastructure.database.cnp_state import completed

            summary = await completed(conn, job, revision, summary, error, now(), self.timezone)
        listing = (job.get("parameters") or {}).get("listing")
        if listing:
            summary = await self._listing_report(conn, job, summary, error)
        changes = {"last_error": error}
        kipa_job = "kipa_revision" in job.get("parameters", {})
        kipa_online = (
            kipa_job and job["kind"] == "refresh" and not job["parameters"].get("kipa_restore")
        )
        if kipa_online:
            state = await conn.scalar(select(jobs.c.progress).where(jobs.c.id == job["id"]))
            changes.update(
                connection_ok=not error,
                connection_checked_at=func.clock_timestamp(),
                connection_http_status=state.get("http_status") if error else 200,
                connection_error=error,
            )
        if "metallservis_revision" in job.get("parameters", {}):
            from app.infrastructure.database.metallservis_import import (
                completed as metallservis_completed,
            )

            changes.update(
                await metallservis_completed(
                    conn, job, revision, summary, error, now(), self.timezone
                )
            )
        if "ridan_revision" in job.get("parameters", {}):
            from app.infrastructure.database.ridan_state import completed as ridan_completed

            changes.update(
                await ridan_completed(conn, job, revision, summary, error, now(), self.timezone)
            )
        status = "failed" if error else "succeeded"
        count = await conn.execute(
            update(jobs)
            .where(
                jobs.c.id == job["id"],
                jobs.c.lease_token == job["lease_token"],
            )
            .values(
                status=status,
                error=error,
                finished_at=func.clock_timestamp(),
                updated_at=func.clock_timestamp(),
                progress=jobs.c.progress if error and not listing else summary or {},
                lease_token=None,
                lease_until=None,
            )
        )
        if count.rowcount != 1:
            raise Conflict("Аренда задания истекла")
        if listing:
            partial = bool(summary and summary.get("incomplete"))
            if partial and not error:
                changes["last_error"] = summary.get(
                    "limitation"
                ) or "Неполный обход. Не обработано категорий: " + str(summary["failed_categories"])
            changes.update(
                connection_ok=not error and not partial,
                connection_checked_at=func.clock_timestamp(),
                connection_http_status=summary.get("http_status") if error else 200,
                connection_error=changes["last_error"],
            )
        if not changes["last_error"] and not (listing and summary.get("incomplete")):
            params = job.get("parameters") or {}
            if params.get("ldrf_snapshot"):
                changes["last_checked_at"] = _snapshot_time(params["ldrf_snapshot"])
            elif (
                not _ldrf_replay(job)
                and not params.get("ridan_restore")
                and not params.get("metallservis_restore")
                and (not kipa_job or kipa_online)
            ):
                changes["last_checked_at"] = func.clock_timestamp()
        if job["source_id"] and job["kind"] != "offer_quote":
            target = update(sources).where(sources.c.id == job["source_id"])
            if kipa_job:
                target = target.where(sources.c.revision == job["parameters"]["kipa_revision"])
                if not kipa_online:
                    changes.pop("last_error", None)
            if "ldrf_revision" in job.get("parameters", {}):
                target = target.where(
                    sources.c.revision == job["parameters"]["ldrf_revision"],
                    sources.c.adapter == "ldrf",
                )
            if changes:
                await conn.execute(target.values(**changes))
        await log(
            conn,
            "price_import" if job["kind"] in {"refresh", "upload"} else job["kind"],
            job["actor"],
            status,
            job_id=job["id"],
            source_id=job["source_id"],
            details=summary or {"error": error},
        )

    async def recover(self) -> None:
        async with self.engine.connect() as conn:
            expired = (
                (
                    await conn.execute(
                        select(jobs.c.id, jobs.c.source_id).where(
                            jobs.c.kind != "catalog_enrich",
                            jobs.c.status == "running",
                            jobs.c.lease_until < func.now(),
                        )
                    )
                )
                .mappings()
                .all()
            )
        for row in expired:
            async with self.engine.begin() as conn:
                if row["source_id"] and (
                    await conn.scalar(
                        select(sources.c.id)
                        .where(
                            sources.c.id == row["source_id"],
                        )
                        .with_for_update(skip_locked=True)
                    )
                    is None
                ):
                    continue
                stale = (
                    (
                        await conn.execute(
                            select(jobs)
                            .where(
                                jobs.c.id == row["id"],
                                jobs.c.status == "running",
                                jobs.c.lease_until < func.now(),
                            )
                            .with_for_update(skip_locked=True)
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if stale is None:
                    continue
                job = dict(stale)
                source = None
                if job["source_id"]:
                    source = (
                        (
                            await conn.execute(
                                select(sources).where(sources.c.id == job["source_id"])
                            )
                        )
                        .mappings()
                        .one()
                    )
                    if await self.discard_obsolete_listing(conn, source, job):
                        continue
                if (
                    _ldrf_source(source) or "ldrf_revision" in job["parameters"]
                ) and not _ldrf_local(job["parameters"]):
                    await self.finish(
                        conn,
                        job,
                        error="Обработка ТД ЛД прервана до сохранения полного снимка. Нужен ручной запуск.",
                    )
                    continue
                if job["attempts"] >= 3 and (
                    not job["parameters"].get("listing")
                    or source
                    and source["adapter"] == PETROVICH
                ):
                    await self.finish(conn, job, error="Истекло время работы обработчика")
                else:
                    if job["parameters"].get("listing"):
                        await self._retry_failed_pages(conn, job["id"])
                    await conn.execute(
                        update(jobs)
                        .where(jobs.c.id == job["id"])
                        .values(
                            status="queued",
                            lease_token=None,
                            lease_until=None,
                            progress={**job["progress"], "stage": "Повтор после прерывания"},
                            updated_at=func.clock_timestamp(),
                        )
                    )
                    await conn.execute(
                        update(outbox).where(outbox.c.job_id == job["id"]).values(sent_at=None)
                    )

    async def dispatch(self, send) -> None:
        async with self.engine.begin() as conn:
            rows = (
                await conn.execute(
                    select(outbox.c.job_id, jobs.c.kind)
                    .join(jobs, jobs.c.id == outbox.c.job_id)
                    .where(
                        outbox.c.sent_at.is_(None),
                        jobs.c.retry_at.is_(None) | (jobs.c.retry_at <= func.now()),
                    )
                    .order_by(outbox.c.created_at)
                    .limit(10)
                    .with_for_update(of=outbox, skip_locked=True)
                )
            ).all()
            for job_id, kind in rows:
                await send(job_id, kind)
                await conn.execute(
                    update(outbox).where(outbox.c.job_id == job_id).values(sent_at=func.now())
                )
