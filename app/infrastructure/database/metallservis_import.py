# app/infrastructure/database/metallservis_import.py
"""Загрузка и возврат полного комплекта московских прайсов в штатном worker."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from time import monotonic
from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from app.application.import_price import ImportFile
from app.application.import_profile import import_hashes
from app.application.source_ports import SourceAccessError, SourceDownload, SourceFormatError
from app.domain import metallservis
from app.domain.catalog import fingerprint
from app.domain.source_schedule import next_check
from app.infrastructure.database.import_store import ImportStore
from app.infrastructure.database.jobs import Conflict, JobRepository
from app.infrastructure.database.schema import jobs, price_lists, sources, suppliers
from app.infrastructure.sources.metallservis import edition, publication
from app.settings import Settings


async def validate(repository: JobRepository, job: dict, source: dict) -> None:
    if (
        source["url"] != metallservis.BASE
        or source["config"].get("parser") != "metallservis"
        or not source["enabled"]
        or not source["full_catalog"]
        or source["code"] != "metallservis"
        or source["auth_required"]
        or source["auth_credentials_encrypted"]
        or source["revision"] != job["parameters"].get("metallservis_revision")
    ):
        raise Conflict("Изменились параметры источника МЕТАЛЛСЕРВИС")
    async with repository.engine.connect() as conn:
        if not await conn.scalar(
            select(suppliers.c.id).where(
                suppliers.c.id == source["supplier_id"],
                suppliers.c.inn == metallservis.INN,
                suppliers.c.kpp == metallservis.KPP,
                suppliers.c.archived_at.is_(None),
            )
        ):
            raise Conflict("Изменились реквизиты АО «МЕТАЛЛСЕРВИС»")


async def completed(
    conn: AsyncConnection,
    job: dict,
    revision: int,
    summary: dict | None,
    error: str | None,
    moment: datetime,
    zone: str,
) -> dict:
    if revision != job["parameters"]["metallservis_revision"]:
        if not error:
            raise Conflict("Изменилась редакция источника МЕТАЛЛСЕРВИС")
        return {}
    source = (
        (await conn.execute(select(sources).where(sources.c.id == job["source_id"])))
        .mappings()
        .one()
    )
    progress = await conn.scalar(select(jobs.c.progress).where(jobs.c.id == job["id"]))
    reports = progress.get("series", [])
    config = dict(source["config"])
    if not error:
        config["metallservis_status"] = reports
        if summary is not None:
            summary.update(series=reports, archive=progress["archive"])
            if summary.get("unchanged_file"):
                summary.update(index_changes=0, reassigned_offers=0)
    result = dict(config=config, next_refresh_at=next_check(source, moment, zone))
    if not job["parameters"].get("metallservis_restore"):
        result.update(
            connection_ok=not error,
            connection_checked_at=func.clock_timestamp(),
            connection_error=error,
            connection_http_status=progress.get("http_status"),
        )
    return result


async def _snapshot(conn: AsyncConnection, sid: UUID, ident: UUID):
    query = select(price_lists).where(
        price_lists.c.source_id == sid,
        price_lists.c.id == ident,
        price_lists.c.accepted_at.is_not(None),
        price_lists.c.path.is_not(None),
    )
    record = (await conn.execute(query)).mappings().one_or_none()
    if not record or not record["summary"].get("archive"):
        raise Conflict("Нет сохранённого архива МЕТАЛЛСЕРВИС для указанной поставки")
    return record


async def restore(repository: JobRepository, price_id: UUID) -> UUID:
    """Ставим на повторный разбор конкретную проверенную редакцию без обращения к сайту."""
    async with repository.engine.begin() as conn:
        source = (
            (
                await conn.execute(
                    select(sources).where(sources.c.adapter == "metallservis").with_for_update()
                )
            )
            .mappings()
            .one()
        )
        await _snapshot(conn, source["id"], price_id)
        if await conn.scalar(
            select(jobs.c.id).where(
                jobs.c.source_id == source["id"], jobs.c.status.in_(("running", "queued"))
            )
        ):
            raise Conflict("Выполняется другое обновление МЕТАЛЛСЕРВИС")
        ident = uuid4()
        await repository.queue_job(conn, ident, source["id"], "metallservis-restore", source=source)
        await conn.execute(
            update(jobs)
            .where(jobs.c.id == ident)
            .values(parameters=jobs.c.parameters.concat(dict(metallservis_restore=str(price_id))))
        )
        return ident


class MetallservisImport:
    def __init__(self, store: ImportStore, settings: Settings):
        self.store = store
        self.settings = settings

    async def execute(
        self, job: dict, source: dict, progress: Callable[..., Awaitable[None]]
    ) -> None:
        start = monotonic()
        await validate(self.store.jobs, job, source)
        previous = await self.store.previous(source["id"])
        baseline = previous["summary"] if previous else {}
        staged = self.store.storage.staging(job["id"])
        target = job["parameters"].get("metallservis_restore")
        reports = []
        meta = {}
        try:
            if target:
                async with self.store.jobs.engine.connect() as conn:
                    snapshot = await _snapshot(conn, source["id"], UUID(target))
                if not await self.store.restore_file(snapshot, staged):
                    raise SourceFormatError(
                        "Не совпадает контрольная сумма сохранённого архива МЕТАЛЛСЕРВИС"
                    )
                meta = dict(snapshot["summary"]["archive"], requests=0, downloads=0, retries=[])
                if meta["sha256"] != snapshot["sha256"]:
                    raise SourceFormatError("Не совпадает паспорт сохранённого архива")
            else:
                await progress(job, stage="МЕТАЛЛСЕРВИС · московский общий архив")
                meta = await publication.download(self.settings, source, staged)
            http_status = None if target else 200
            download = SourceDownload(
                meta["final_url"], meta.get("etag"), meta.get("last_modified")
            )
            # Перепаковка без смены имён и содержимого не меняет ни одну позицию.
            signatures = {name: info["sha256"] for name, info in meta["members"].items()}
            hashes = import_hashes(source, edition.VERSION + ":" + fingerprint(signatures))
            if baseline.get("import_profile_hash") == hashes["import_profile_hash"]:
                reports = [dict(r, status="unchanged") for r in baseline["series"]]
                await progress(
                    job,
                    stage="МЕТАЛЛСЕРВИС · книги не изменились",
                    series=reports,
                    archive=meta,
                    http_status=http_status,
                )
                await self.store.unchanged(job, source, previous, download, "unchanged_file")
                return
            await progress(
                job, stage="МЕТАЛЛСЕРВИС · чтение XLS", archive=meta, http_status=http_status
            )
            parsed = await asyncio.to_thread(
                edition.read, staged, meta, {} if target else baseline, self.settings, reports
            )
            file = ImportFile(
                staged,
                meta["sha256"],
                meta["size"],
                meta["filename"],
                download,
                datetime.fromisoformat(meta["received_at"]),
                "archive" if target else "website",
            )
            await progress(
                job,
                stage="МЕТАЛЛСЕРВИС · публикация",
                series=reports,
                archive=meta,
                http_status=http_status,
            )
            await self.store.accept(
                job,
                source,
                parsed,
                file,
                dict(
                    **hashes,
                    archive=meta,
                    series=reports,
                    source_revision=source["revision"],
                    restored_from=target,
                    prepare_seconds=round(monotonic() - start, 3),
                ),
            )
        except (SourceAccessError, SourceFormatError) as exc:
            for info in reports:
                if info["status"] == "accepted":
                    info.update(status="error", reason="Весь архив отклонён")
            await progress(
                job,
                stage="МЕТАЛЛСЕРВИС · редакция не принята",
                series=reports,
                archive=meta,
                http_status=None if target else exc.http_status or meta.get("http_status"),
            )
            raise
        finally:
            staged.unlink(missing_ok=True)
