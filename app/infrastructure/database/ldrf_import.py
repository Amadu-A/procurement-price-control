# app/infrastructure/database/ldrf_import.py
"""Один экспорт ТД ЛД на задание, локальный разбор и атомарная публикация."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from time import monotonic
from uuid import UUID

from sqlalchemy import select

from app.application.import_price import ImportFile
from app.application.import_profile import import_hashes
from app.application.source_ports import (
    LdrfReview,
    SourceAccessError,
    SourceConnectionResult,
    SourceDownload,
    SourceFormatError,
    SourcePriceList,
)
from app.domain.ldrf import CODE, URL
from app.infrastructure.database.import_store import ImportStore
from app.infrastructure.database.imports import latest
from app.infrastructure.database.jobs import Conflict, _snapshot_time
from app.infrastructure.database.ldrf_registration import _previous, snapshot_path
from app.infrastructure.database.schema import jobs
from app.infrastructure.sources import ldrf_http
from app.infrastructure.storage import digest
from app.settings import Settings

Progress = Callable[..., Awaitable[None]]
logger = logging.getLogger(__name__)


def _parse(path: Path) -> SourcePriceList:
    from app.infrastructure.sources.ldrf import parse_snapshot

    return parse_snapshot(path)


def _verify(path: Path, size: int, sha256: str) -> None:
    try:
        if path.is_file() and path.stat().st_size == size and digest(path) == sha256:
            return
    except OSError:
        pass
    raise SourceFormatError("Не найден целый снимок ТД ЛД с подтверждённой контрольной суммой")


class LdrfImport:
    def __init__(
        self,
        store: ImportStore,
        settings: Settings,
        record_connection: Callable[[dict, SourceConnectionResult], Awaitable[bool]],
    ) -> None:
        self.store = store
        self.jobs = store.jobs
        self.storage = store.storage
        self.settings = settings
        self.record_connection = record_connection

    async def _fetch(self, job: dict, source: dict) -> dict:
        try:
            try:
                self.settings.check_secret("ldrf_openapi_token")
            except ValueError:
                raise SourceAccessError(
                    "Для ТД ЛД не настроен действительный ключ доступа", temporary=False
                ) from None
            await self.jobs.begin_ldrf(job, source)
            snapshot = await asyncio.to_thread(
                ldrf_http.fetch,
                self.settings.ldrf_openapi_token,
                self.storage.path("ldrf"),
                max_bytes=self.settings.ldrf_max_bytes,
                read_timeout=self.settings.ldrf_read_timeout_seconds,
            )
        except (SourceAccessError, SourceFormatError) as error:
            if isinstance(error, SourceAccessError) and error.http_status == 429:
                await self.jobs.fail_ldrf(job, source, error.retry_after)
            await self.record_connection(
                source, SourceConnectionResult(False, error.http_status, str(error))
            )
            raise
        await self.jobs.save_ldrf_snapshot(job, source, snapshot)
        return snapshot

    async def _rollback(self, source: dict, ident: UUID) -> ImportFile:
        async with self.jobs.engine.connect() as conn:
            previous = await _previous(conn, source["id"], ident)
        path = self.storage.path(previous["path"])
        await asyncio.to_thread(_verify, path, previous["size"], previous["sha256"])
        return ImportFile(
            path,
            previous["sha256"],
            previous["size"],
            previous["filename"],
            None,
            previous["received_at"],
            previous["origin"],
        )

    async def _file(self, job: dict, source: dict, progress: Progress) -> tuple[ImportFile, dict]:
        params = job["parameters"]
        if rollback := params.get("ldrf_rollback"):
            await progress(job, stage="Проверка принятого ранее прайса ЛД")
            return await self._rollback(source, UUID(rollback)), {"restored_from": rollback}
        if "ldrf_snapshot" in params:
            snapshot = params["ldrf_snapshot"]
            checked = _snapshot_time(snapshot)
            path = snapshot_path(self.storage, snapshot["sha256"])
            await progress(job, stage="Проверка контрольной суммы выгрузки ЛД")
            await asyncio.to_thread(_verify, path, snapshot["size"], snapshot["sha256"])
        else:
            await progress(job, stage="Получение прайса и остатков ЛД")
            snapshot = await self._fetch(job, source)
            checked = _snapshot_time(snapshot)
            path = snapshot_path(self.storage, snapshot["sha256"])
        if not params.get("ldrf_approved") and (
            not source.get("connection_checked_at") or source["connection_checked_at"] < checked
        ):
            if not await self.record_connection(
                source, SourceConnectionResult(True, 200, checked_at=checked)
            ):
                raise Conflict("Настройки ТД ЛД изменились после получения выгрузки")
        filename = "ldrf_products.json"
        file = ImportFile(
            path,
            snapshot["sha256"],
            snapshot["size"],
            filename,
            SourceDownload(URL, filename=filename),
            checked,
            "website",
        )
        return file, {
            "http_status": 200,
            "download_seconds": snapshot["seconds"],
            "download_bytes": file.size,
            "ldrf_approved": bool(params.get("ldrf_approved")),
        }

    async def _release(self, job: dict, file: ImportFile) -> None:
        """После фиксации удаляем только рабочую копию, не архив и не следующий снимок."""
        sid = job["source_id"]
        try:
            async with self.jobs.engine.begin() as conn:
                await self.jobs.lock_source(conn, sid)
                recent = await conn.scalar(
                    select(jobs.c.id)
                    .where(jobs.c.source_id == sid)
                    .order_by(jobs.c.created_at.desc(), jobs.c.id.desc())
                    .limit(1)
                )
                if recent != job["id"]:
                    return
                current = await latest(conn, sid)
                if not current or not current["path"]:
                    return
                archive = self.storage.path(current["path"])
                # У семантически идентичных JSON могут отличаться SHA и размер файла.
                if (
                    archive != file.staged
                    and archive.is_file()
                    and archive.stat().st_size == current["size"]
                ):
                    file.staged.unlink(missing_ok=True)
        except Exception:
            # Публикация уже зафиксирована. Сбой уборки не должен дать новый запуск.
            logger.warning(
                "Не удалось освободить рабочий файл ТД ЛД после публикации %s", job["id"]
            )

    async def execute(self, job: dict, source: dict, progress: Progress) -> None:
        if (
            source["adapter"] != "ldrf"
            or source["code"] != CODE
            or source["url"] != URL
            or source["id"] != job["source_id"]
            or source["revision"] != job["parameters"].get("ldrf_revision")
            or job["kind"] != "refresh"
        ):
            raise Conflict("Задание ТД ЛД не соответствует подключённому источнику")
        file, report = await self._file(job, source, progress)
        await progress(job, stage="Разбор прайса и остатков ЛД", **report)
        started = monotonic()
        parsed = await asyncio.to_thread(_parse, file.staged)
        try:
            report.update(
                **import_hashes(source, parsed.parser_version),
                source_revision=source["revision"],
                parse_seconds=round(monotonic() - started, 3),
            )
            await progress(job, stage="Проверка и публикация прайса ЛД", **parsed.counts)
            await self.store.accept(job, source, parsed, file, report)
        except LdrfReview:
            await progress(job, stage="Снимок ЛД требует подтверждения", ldrf_review=True)
            raise
        finally:
            if close := getattr(parsed.rows, "close", None):
                try:
                    await asyncio.to_thread(close)
                except Exception:
                    logger.warning("Не удалось освободить временные строки прайса ЛД %s", job["id"])
        if not job["parameters"].get("ldrf_rollback"):
            await self._release(job, file)
