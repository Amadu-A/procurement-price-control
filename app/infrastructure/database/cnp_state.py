# app/infrastructure/database/cnp_state.py
"""Закрепление статуса CNP вместе с фиксацией импорта и ближайшим календарным сроком."""

from datetime import datetime
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.cnp import BASE, INN, KPP, RETAIL, SPARES, TITLES, activation
from app.domain.source_schedule import next_check
from app.infrastructure.database.jobs import Conflict, JobRepository
from app.infrastructure.database.schema import jobs, sources, suppliers


async def validate(repository: JobRepository, job: dict, source: dict) -> None:
    params = job["parameters"]
    if (
        source["url"] != BASE
        or source["config"].get("parser") != "cnp"
        or not source["enabled"]
        or source["code"] != params.get("cnp_code")
        or params.get("retry_revision") != source["revision"]
        or source["auth_required"]
        or source["auth_credentials_encrypted"]
    ):
        raise Conflict("Изменились настройки CNP, обновите обе серии заново")
    async with repository.engine.connect() as conn:
        if not await conn.scalar(
            select(suppliers.c.id).where(
                suppliers.c.id == source["supplier_id"],
                suppliers.c.inn == INN,
                suppliers.c.kpp == KPP,
                suppliers.c.archived_at.is_(None),
            )
        ):
            raise Conflict("Проверьте реквизиты CNP Russia")


async def follow(
    repository: JobRepository, job: dict, source: dict, links: dict, error: str
) -> None:
    """Снимок ссылок передаётся по штатной очереди. Повтор ведущего задания безопасен."""
    async with repository.engine.begin() as conn:
        await repository.lock_active(conn, job)
        child = (
            (
                await conn.execute(
                    select(sources)
                    .where(
                        sources.c.supplier_id == source["supplier_id"],
                        sources.c.adapter == "cnp",
                        sources.c.code == SPARES,
                    )
                    .with_for_update()
                )
            )
            .mappings()
            .one()
        )
        if await conn.scalar(
            select(jobs.c.id).where(
                jobs.c.source_id == child["id"],
                jobs.c.parameters["cnp_parent"].astext == str(job["id"]),
            )
        ):
            return
        if await conn.scalar(
            select(jobs.c.id).where(
                jobs.c.source_id == child["id"], jobs.c.status.in_(("queued", "running"))
            )
        ):
            return
        ident = uuid4()
        await repository.queue_job(conn, ident, child["id"], "cnp-cycle", source=child)
        await conn.execute(
            update(jobs)
            .where(jobs.c.id == ident)
            .values(
                parameters=jobs.c.parameters.concat(
                    dict(cnp_parent=str(job["id"]), cnp_links=links, cnp_error=error)
                )
            )
        )


async def completed(
    conn: AsyncConnection,
    job: dict,
    revision: int,
    summary: dict | None,
    error: str | None,
    moment: datetime,
    zone: str,
) -> dict:
    params = job["parameters"]
    if revision != params["retry_revision"]:
        if not error:
            raise Conflict("Изменилась редакция источника CNP")
        return {}
    code = params["cnp_code"]
    current = (
        (await conn.execute(select(sources).where(sources.c.id == job["source_id"])))
        .mappings()
        .one()
    )
    master = (
        current
        if code == RETAIL
        else (
            await conn.execute(
                select(sources)
                .where(
                    sources.c.supplier_id == current["supplier_id"],
                    sources.c.code == RETAIL,
                    sources.c.adapter == "cnp",
                )
                .with_for_update()
            )
        )
        .mappings()
        .one()
    )
    progress = await conn.scalar(select(jobs.c.progress).where(jobs.c.id == job["id"]))
    reports = progress.get("series", [])
    if error:
        reports = [r for r in reports if r["status"] in {"pending", "error"}]
        # Ошибка чтения страницы не является отзывом ранее подтверждённого выпуска.
        if "cnp_editions" not in progress:
            reports.extend(
                r
                for r in master["config"].get("cnp_status", [])
                if r["key"] == code and r["status"] == "pending" and activation(r["stamp"]) > moment
            )
        reports.append(
            dict(
                key=code,
                title=TITLES[code],
                status="error",
                stamp=progress.get("stamp"),
                reason=error,
            )
        )
    combined = [r for r in master["config"].get("cnp_status", []) if r["key"] != code] + reports
    combined.sort(key=lambda r: (r["key"], r.get("stamp") or ""))
    config = dict(master["config"], cnp_status=combined)
    pending = [r["stamp"] for r in combined if r["status"] == "pending"]
    config["cnp_pending"] = min(pending, default=None)
    if "cnp_editions" in progress:
        config.setdefault("cnp_editions", {})[code] = progress["cnp_editions"]
    check = next_check(dict(master, config=config), moment, zone)
    # Обработка могла пересечь полночь после разбора страницы.
    if check and any(
        r["status"] == "pending" and activation(r["stamp"]) <= moment for r in reports
    ):
        check = moment
    await conn.execute(
        update(sources)
        .where(sources.c.id == master["id"])
        .values(config=config, next_refresh_at=check)
    )
    await conn.execute(
        update(sources)
        .where(sources.c.id == job["source_id"])
        .values(
            connection_checked_at=func.clock_timestamp(),
            connection_ok=not error,
            connection_http_status=progress.get("http_status") if error else 200,
            connection_error=error,
        )
    )
    return dict(summary or {}, series=reports)
