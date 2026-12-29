# app/infrastructure/database/ldrf_registration.py
"""Подключение торгового дома ЛД и его единственного управляемого экспорта."""

import asyncio
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import RowMapping, func, insert, or_, select, true, update
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.ldrf import CODE, INN, KPP, URL
from app.domain.source_schedule import MOSCOW_TIMEZONE, next_check, schedule_timezone
from app.infrastructure.database.jobs import Conflict, JobRepository, log
from app.infrastructure.database.schema import jobs, price_lists, sources, suppliers
from app.infrastructure.storage import Storage, digest

DETAILS = {
    "legal_name": "Общество с ограниченной ответственностью «Торговый Дом „ЛД“»",
    "website_url": "https://лд.рф/",
    "email": "office@chsgs.ru",
    "phone": "+7 351 730-47-47",
    "notes": (
        "ОГРН 1177456075928. Юридический адрес — 454010, Челябинская область, город Челябинск, "
        "Енисейская ул., д. 56, этаж 2, помещение 1, строение 3. Директор — Мандриков Константин "
        "Александрович. График работы — пн–пт 08:30–17:30."
    ),
}


async def _owner(conn: AsyncConnection) -> UUID:
    # Совпадение имени или сайта только обнаруживает заготовку, но не подтверждает юрлицо.
    site = r"^https?://(www\.)?(лд\.рф|xn--d1an\.xn--p1ai)(/|$)"
    name = r'\m(тд|торговый дом)\M[ «„“”"]+лд\M'
    linked = select(sources.c.supplier_id).where(
        or_(sources.c.code == CODE, sources.c.adapter == "ldrf", sources.c.url.op("~*")(site))
    )
    statement = select(suppliers).where(
        or_(
            suppliers.c.inn == INN,
            suppliers.c.slug == "ldrf",
            suppliers.c.id.in_(linked),
            suppliers.c.name.op("~*")(name),
            suppliers.c.legal_name.op("~*")(name),
            # Домен общий у торгового дома и ЛД ПРАЙД. Он выявляет заготовку
            # без ИНН, но не делает другого продавца претендентом на этот прайс.
            suppliers.c.website_url.op("~*")(site) & (func.coalesce(suppliers.c.inn, "") == ""),
        )
    )
    records = (await conn.execute(statement.with_for_update())).mappings().all()
    if not records:
        sid = uuid4()
        await conn.execute(
            insert(suppliers).values(
                id=sid, name="ООО «ТД „ЛД“»", slug="ldrf", inn=INN, kpp=KPP, **DETAILS
            )
        )
        return sid
    if len(records) != 1 or records[0]["archived_at"]:
        raise Conflict("Неоднозначная или архивная карточка ТД ЛД. Проверьте ИНН, КПП и источники.")
    row = records[0]
    if (row["inn"], row["kpp"]) != (INN, KPP):
        raise Conflict("Для привязки прайса ТД ЛД требуются подтверждённые ИНН и КПП")
    missing = {key: value for key, value in DETAILS.items() if not row[key]}
    if missing:
        await conn.execute(
            update(suppliers)
            .where(suppliers.c.id == row["id"])
            .values(**missing, updated_at=func.now())
        )
    return row["id"]


async def _existing(conn: AsyncConnection, sid: UUID) -> RowMapping | None:
    rows = (
        (await conn.execute(select(sources).where(sources.c.supplier_id == sid).with_for_update()))
        .mappings()
        .all()
    )
    if not rows:
        return None
    if len(rows) != 1:
        raise Conflict("У ТД ЛД несколько источников. Уточните привязку прайсов до регистрации.")
    source = rows[0]
    if source["kind"] != "xlsx" or source["auth_required"] or source["auth_credentials_encrypted"]:
        raise Conflict("Источник ТД ЛД имеет несовместимые настройки подключения")
    if (
        source["adapter"] == "ldrf"
        and source["code"] == CODE
        and source["url"] == URL
        and source["full_catalog"]
        and source["config"].get("parser") == "ldrf"
        and not source["config"].get("listing")
    ):
        return source
    # Меняем только чистую заготовку, без настроек оператора и истории других выгрузок.
    if (
        source["adapter"] != "generic"
        or source["code"] not in {"main", CODE}
        or source["config"]
        or source["enabled"]
        or source["url"]
        or source["full_catalog"]
        or source["refresh_interval_hours"]
        or await conn.scalar(select(jobs.c.id).where(jobs.c.source_id == source["id"]))
        or await conn.scalar(
            select(price_lists.c.id).where(price_lists.c.source_id == source["id"])
        )
    ):
        raise Conflict("У ТД ЛД уже есть настроенный источник. Требуется сверить его назначение.")
    return source


async def register(
    repository: JobRepository, zone: str, *, start: bool = True, initial: dict | None = None
) -> dict:
    """Создаёт календарь и первое задание атомарно. Повторный запуск ничего не ставит."""
    if initial is not None and (not start or not initial):
        raise Conflict("Для приёмки сохранённого снимка нужно первое задание ТД ЛД")
    async with repository.engine.begin() as conn:
        await conn.execute(select(func.pg_advisory_xact_lock(func.hashtext("procurement/ldrf"))))
        sid = await _owner(conn)
        current = await _existing(conn, sid)
        if not current or current["adapter"] != "ldrf":
            ident = current["id"] if current else uuid4()
            clock = schedule_timezone({"adapter": "ldrf"}, zone)
            values = dict(
                name="Прайс и остатки ЛД",
                code=CODE,
                adapter="ldrf",
                kind="xlsx",
                url=URL,
                enabled=True,
                full_catalog=True,
                config={
                    "parser": "ldrf",
                    "adapter": "ldrf",
                    "allowed_hosts": [urlsplit(URL).hostname],
                    "schedule_timezone": clock,
                },
                refresh_interval_hours=168,
                refresh_weekday=5,
                refresh_time="03:00" if clock == MOSCOW_TIMEZONE else "00:00",
            )
            values["next_refresh_at"] = next_check(values, datetime.now(UTC), zone)
            if current:
                statement = (
                    update(sources)
                    .where(sources.c.id == ident)
                    .values(**values, revision=sources.c.revision + 1, updated_at=func.now())
                )
            else:
                statement = insert(sources).values(id=ident, supplier_id=sid, **values)
            source = (await conn.execute(statement.returning(sources))).mappings().one()
            await log(
                conn, "source_update", "bootstrap", "succeeded", supplier_id=sid, source_id=ident
            )
            if start:
                await repository.queue_job(
                    conn, uuid4(), ident, "bootstrap", source=source, ldrf_snapshot=initial
                )
        return await _status(conn)


async def _status(conn: AsyncConnection) -> dict:
    recent = (
        select(jobs.c.id.label("job_id"), jobs.c.status)
        .where(jobs.c.source_id == sources.c.id)
        .order_by(jobs.c.created_at.desc())
        .limit(1)
        .correlate(sources)
        .lateral()
    )
    statement = (
        select(
            sources.c.supplier_id,
            sources.c.id.label("source_id"),
            sources.c.enabled,
            sources.c.refresh_interval_hours,
            sources.c.refresh_time,
            sources.c.refresh_weekday,
            sources.c.config["schedule_timezone"].astext.label("timezone"),
            sources.c.next_refresh_at,
            sources.c.last_checked_at,
            sources.c.connection_http_status,
            price_lists.c.id.label("price_list_id"),
            price_lists.c.accepted_at,
            recent.c.job_id,
            recent.c.status,
        )
        .select_from(sources)
        .outerjoin(recent, true())
        .outerjoin(
            price_lists, (price_lists.c.source_id == sources.c.id) & price_lists.c.is_current
        )
        .where(sources.c.adapter == "ldrf", sources.c.code == CODE)
    )
    row = (await conn.execute(statement)).mappings().one_or_none()
    return dict(row) if row else {"status": "not_registered"}


async def status(repository: JobRepository) -> dict:
    """Показывает состояние без обращения к поставщику."""
    async with repository.engine.connect() as conn:
        return await _status(conn)


def snapshot_path(storage: Storage, sha256: str) -> Path:
    """Путь к полной выгрузке задаётся её содержимым, не параметрами формы."""
    if not isinstance(sha256, str) or not re.fullmatch("[0-9a-f]{64}", sha256):
        raise Conflict("Не подтверждена контрольная сумма снимка ТД ЛД")
    return storage.path(f"ldrf/{sha256}.json")


async def _rejected(conn: AsyncConnection, source, ident: UUID) -> dict:
    job = (
        (
            await conn.execute(
                select(jobs).where(
                    jobs.c.source_id == source["id"], jobs.c.id == ident, jobs.c.status == "failed"
                )
            )
        )
        .mappings()
        .one_or_none()
    )
    if not (
        job
        and job["finished_at"]
        and job["progress"].get("ldrf_review") is True
        and job["parameters"].get("ldrf_snapshot")
        and job["parameters"].get("ldrf_revision") == source["revision"]
        and not job["parameters"].get("ldrf_approved")
        and not job["parameters"].get("ldrf_rollback")
    ):
        raise Conflict("Нет спорного снимка ТД ЛД для подтверждения по этому заданию")
    if await conn.scalar(
        select(jobs.c.id).where(
            jobs.c.source_id == source["id"],
            jobs.c.id != ident,
            or_(jobs.c.created_at > job["created_at"], jobs.c.finished_at > job["finished_at"]),
        )
    ) or await conn.scalar(
        select(price_lists.c.id).where(
            price_lists.c.source_id == source["id"], price_lists.c.accepted_at > job["finished_at"]
        )
    ):
        raise Conflict("После спорного снимка уже было другое обновление ТД ЛД")
    return job["parameters"]["ldrf_snapshot"]


async def _previous(conn: AsyncConnection, source_id: UUID, ident: UUID) -> RowMapping:
    current = (
        select(price_lists.c.sha256)
        .where(price_lists.c.source_id == source_id, price_lists.c.is_current)
        .scalar_subquery()
    )
    statement = (
        select(price_lists)
        .join(jobs, price_lists.c.job_id == jobs.c.id)
        .where(
            price_lists.c.source_id == source_id,
            jobs.c.source_id == source_id,
            jobs.c.status == "succeeded",
            price_lists.c.sha256 != current,
            ~price_lists.c.is_current,
        )
        .order_by(price_lists.c.accepted_at.desc())
        .limit(1)
    )
    previous = (await conn.execute(statement)).mappings().one_or_none()
    if not previous or previous["id"] != ident or not previous["path"] or previous["removed_at"]:
        raise Conflict("Для отката укажите предыдущий сохранённый прайс ТД ЛД")
    return previous


@dataclass(frozen=True)
class _Replay:
    source: RowMapping
    path: Path
    sha: str
    size: int
    snapshot: dict | None = None

    def verified(self) -> bool:
        try:
            return (
                self.path.is_file()
                and self.path.stat().st_size == self.size
                and digest(self.path) == self.sha
            )
        except OSError:
            return False


async def _candidate(
    conn: AsyncConnection, storage: Storage, action: str, ident: UUID, *, lock: bool = False
) -> _Replay:
    stmt = select(sources).where(
        sources.c.adapter == "ldrf", sources.c.code == CODE, sources.c.enabled
    )
    source = (await conn.execute(stmt.with_for_update() if lock else stmt)).mappings().one_or_none()
    if source is None:
        raise Conflict("Источник ТД ЛД не подключён")
    sid = source["id"]
    if await conn.scalar(
        select(jobs.c.id).where(jobs.c.source_id == sid, jobs.c.status.in_(("queued", "running")))
    ):
        raise Conflict("У ТД ЛД уже выполняется задание")
    if action == "accept":
        snapshot = await _rejected(conn, source, ident)
        path = snapshot_path(storage, snapshot.get("sha256"))
        return _Replay(source, path, snapshot["sha256"], snapshot["size"], snapshot)
    if action == "rollback":
        previous = await _previous(conn, sid, ident)
        return _Replay(source, storage.path(previous["path"]), previous["sha256"], previous["size"])
    raise Conflict("Неизвестная операция ТД ЛД")


async def replay(container, action: str, ident: UUID) -> UUID:
    """Проверяем файл вне транзакции. Перед запуском заново сверяем историю под блокировкой."""
    async with container.jobs.engine.connect() as conn:
        candidate = await _candidate(conn, container.storage, action, ident)
    if not await asyncio.to_thread(candidate.verified):
        raise Conflict("Не найден целый файл с подтверждённой контрольной суммой ТД ЛД")
    async with container.jobs.engine.begin() as conn:
        if candidate != await _candidate(conn, container.storage, action, ident, lock=True):
            raise Conflict("Источник или выбранный снимок ТД ЛД изменился за время проверки")
        options = {"ldrf_approved": True} if action == "accept" else {"ldrf_rollback": str(ident)}
        job_id = uuid4()
        await container.jobs.queue_job(
            conn,
            job_id,
            candidate.source["id"],
            "ldrf-" + action,
            source=candidate.source,
            ldrf_snapshot=candidate.snapshot,
        )
        await conn.execute(
            update(jobs)
            .where(jobs.c.id == job_id)
            .values(parameters=jobs.c.parameters.concat(options))
        )
        return job_id
