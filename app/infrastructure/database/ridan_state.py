# app/infrastructure/database/ridan_state.py
"""Закрепление текущих серий и времени активации в транзакции рабочего задания."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain import ridan
from app.domain.cnp import activation
from app.domain.source_schedule import next_check
from app.infrastructure.database.jobs import Conflict, JobRepository
from app.infrastructure.database.schema import jobs, price_lists, sources, suppliers


async def validate(repository: JobRepository, job: dict, source: dict) -> None:
    if (
        source["url"] != ridan.BASE
        or source["config"].get("parser") != "ridan"
        or not source["enabled"]
        or source["code"] != "ridan"
        or source["auth_required"]
        or source["auth_credentials_encrypted"]
        or source["revision"] != job["parameters"].get("ridan_revision")
    ):
        raise Conflict("Изменились параметры источника Ридан")
    async with repository.engine.connect() as conn:
        if not await conn.scalar(
            select(suppliers.c.id).where(
                suppliers.c.id == source["supplier_id"],
                suppliers.c.inn == ridan.INN,
                suppliers.c.kpp == ridan.KPP,
                suppliers.c.archived_at.is_(None),
            )
        ):
            raise Conflict("Изменились реквизиты ООО «Ридан Трейд»")


async def completed(
    conn: AsyncConnection,
    job: dict,
    revision: int,
    summary: dict | None,
    error: str | None,
    moment: datetime,
    zone: str,
) -> dict:
    if revision != job["parameters"]["ridan_revision"]:
        if not error:
            raise Conflict("Изменилась редакция источника Ридан")
        return {}
    source = (
        (await conn.execute(select(sources).where(sources.c.id == job["source_id"])))
        .mappings()
        .one()
    )
    progress = await conn.scalar(select(jobs.c.progress).where(jobs.c.id == job["id"]))
    reports = progress.get("series", [])
    config = dict(source["config"])
    if error:
        for report in reports:
            if report["status"] == "accepted":
                report.update(status="error", reason=error)
    else:
        config.update(
            ridan_status=reports,
            ridan_future=progress["ridan_future"],
            ridan_editions=progress["ridan_editions"],
        )
        config["ridan_pending"] = min(
            (stamp for group in config["ridan_future"].values() for stamp in group), default=None
        )
    issues = [r["reason"] for r in reports if r["status"] in {"error", "partial"}]
    reason = error or (
        "Неполная проверка Ридан · " + " / ".join(dict.fromkeys(issues))[:850] if issues else None
    )
    if summary is not None:
        summary.update(series=reports, incomplete=bool(reason))
        if summary.get("unchanged_file"):
            summary.update(index_changes=0, reassigned_offers=0)
    check = next_check(dict(source, config=config), moment, zone)
    if (
        check
        and not error
        and config.get("ridan_pending")
        and activation(config["ridan_pending"]) <= moment
    ):
        check = moment
    if job["parameters"].get("ridan_restore"):
        return dict(config=config, next_refresh_at=check, last_error=reason)
    return dict(
        config=config,
        next_refresh_at=check,
        last_error=reason,
        connection_ok=not reason,
        connection_checked_at=func.clock_timestamp(),
        connection_error=reason,
        connection_http_status=progress.get("http_status"),
    )


async def restore(repository: JobRepository, price_id: UUID, series: str) -> UUID:
    """Отдельная операторская команда. Все прочие серии остаются действующими."""
    async with repository.engine.begin() as conn:
        source = (
            (
                await conn.execute(
                    select(sources).where(sources.c.adapter == "ridan").with_for_update()
                )
            )
            .mappings()
            .one()
        )
        snapshot = await conn.scalar(
            select(price_lists.c.summary).where(
                price_lists.c.id == price_id,
                price_lists.c.source_id == source["id"],
                price_lists.c.accepted_at.is_not(None),
            )
        )
        chosen = (snapshot or {}).get("ridan_editions", {}).get(series)
        if not chosen or series not in source["config"].get("ridan_editions", {}):
            raise Conflict("Нет принятой редакции серии")
        if await conn.scalar(
            select(jobs.c.id).where(
                jobs.c.source_id == source["id"], jobs.c.status.in_(("running", "queued"))
            )
        ):
            raise Conflict("Выполняется другое обновление Ридан")
        ident = uuid4()
        await repository.queue_job(conn, ident, source["id"], "ridan-restore", source=source)
        await conn.execute(
            update(jobs)
            .where(jobs.c.id == ident)
            .values(
                parameters=jobs.c.parameters.concat(
                    dict(ridan_restore={series: chosen}, restored_from=str(price_id))
                )
            )
        )
        return ident
