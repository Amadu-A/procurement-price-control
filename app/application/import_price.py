# app/application/import_price.py
"""Единый сценарий для ручной загрузки и получения прайса поставщика."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Protocol
from urllib.parse import unquote, urlsplit

from app.application.import_profile import import_hashes, lotar_date
from app.application.source_ports import (
    SourceAccessError,
    SourceConnectionResult,
    SourceDownload,
    SourceFormatError,
    SourcePriceList,
)
from app.application.timing import timed
from app.domain import kipa


@dataclass(frozen=True, slots=True)
class ImportFile:
    staged: Path
    sha256: str
    size: int
    filename: str
    download: SourceDownload | None
    received_at: datetime
    origin: str


class ImportPort(Protocol):
    async def previous(self, source_id): ...
    async def restore_file(self, previous: dict, target: Path) -> bool: ...
    async def accept(self, job, source, parsed, file, report): ...
    async def unchanged(self, job, source, previous, download, reason): ...


class DownloadPort(Protocol):
    def download(self, source, path, previous) -> SourceDownload: ...


class ImportPrice:
    def __init__(
        self,
        store: ImportPort,
        downloader: DownloadPort,
        parse: Callable[..., SourcePriceList],
        staged: Callable[..., Path],
        digest: Callable[[Path], str],
        safe_name: Callable[[str], str],
        timeout: int,
        algorithm: Callable[[dict], str],
        record_connection: Callable,
        vi_timeout: int | None = None,
        listings: dict | None = None,
        adl=None,
        ldrf=None,
        cnp=None,
        ridan=None,
        metallservis=None,
        kipa_import=None,
    ) -> None:
        self.ridan = ridan
        self.metallservis = metallservis
        self.kipa_import = kipa_import
        self.cnp = cnp
        self.store = store
        self.adl = adl
        self.ldrf = ldrf
        self.listings = listings or {}
        self.downloader = downloader
        self.parse = parse
        self.staged = staged
        self.digest = digest
        self.safe_name = safe_name
        self.timeout = timeout
        self.algorithm = algorithm
        self.record_connection = record_connection
        self.vi_timeout = vi_timeout or timeout

    async def download_file(self, source: dict, path: Path, conditional: SourceDownload | None):
        try:
            download = await asyncio.to_thread(self.downloader.download, source, path, conditional)
        except (SourceAccessError, SourceFormatError) as error:
            await self.record_connection(
                source, SourceConnectionResult(False, error.http_status, str(error))
            )
            raise
        await self.record_connection(
            source, SourceConnectionResult(True, 304 if download.not_modified else 200)
        )
        return download

    @timed
    async def execute(self, job: dict, source: dict, progress: Callable) -> None:
        if kipa.matches(source) or "kipa_revision" in (job.get("parameters") or {}):
            if self.kipa_import is None or not kipa.matches(source):
                raise SourceFormatError("Изменился профиль насосов КИПА")
            await self.kipa_import.execute(job, source, progress)
            return
        if source["adapter"] == "metallservis" or "metallservis_revision" in (
            job.get("parameters") or {}
        ):
            if (
                self.metallservis is None
                or source["adapter"] != "metallservis"
                or job["kind"] != "refresh"
            ):
                raise SourceFormatError("Для МЕТАЛЛСЕРВИС требуется проверка общего архива")
            await self.metallservis.execute(job, source, progress)
            return
        if source["adapter"] == "ridan" or "ridan_revision" in (job.get("parameters") or {}):
            if self.ridan is None or source["adapter"] != "ridan" or job["kind"] != "refresh":
                raise SourceFormatError("Для Ридан требуется проверка всех публикаций с сайта")
            await self.ridan.execute(job, source, progress)
            return
        if source["adapter"] == "cnp" or "cnp_code" in (job.get("parameters") or {}):
            if self.cnp is None or source["adapter"] != "cnp" or job["kind"] != "refresh":
                raise SourceFormatError("Для CNP требуется проверка публикаций с сайта")
            await self.cnp.execute(job, source, progress)
            return
        if source["adapter"] == "ldrf" or "ldrf_revision" in (job.get("parameters") or {}):
            if self.ldrf is None or source["adapter"] != "ldrf" or job["kind"] != "refresh":
                raise SourceFormatError("Для ТД ЛД требуется задание выгрузки прайса и остатков")
            await self.ldrf.execute(job, source, progress)
            return
        if source["adapter"] == "adl":
            await self.adl.execute(job, source, progress)
            return
        start = monotonic()
        path = self.staged(job["id"])
        adapter = self.listings.get(source["adapter"])
        if adapter:
            if job["kind"] != "refresh" or not job["parameters"].get("listing"):
                raise SourceFormatError("Ожидалось задание обхода каталога")
            if source["config"].get("listing_mode") == "registry":
                await adapter.import_registry(job, source)
                return
            # Длительность получения каталога ограничена временем на каждую страницу.
            # Файл публикации отделён от очистки старых загруженных вручную книг.
            path = path.with_suffix(f".{job['lease_token']}.jsonl")
            try:
                parsed = await adapter.snapshot(job, source, path, progress)
                seconds = round(monotonic() - start, 3)
                await progress(job, **{**parsed.counts, "stage": "Публикация каталога"})
                sha = await asyncio.to_thread(self.digest, path)
                file = ImportFile(
                    path,
                    sha,
                    path.stat().st_size,
                    f"{source['code']}.jsonl",
                    SourceDownload(source["url"]),
                    datetime.now(UTC),
                    "website",
                )
                await self.store.accept(
                    job,
                    source,
                    parsed,
                    file,
                    {
                        **import_hashes(source, parsed.parser_version),
                        "source_revision": source["revision"],
                        "download_seconds": seconds,
                    },
                )
            finally:
                path.unlink(missing_ok=True)
            return
        previous = await self.store.previous(source["id"])
        hashes = import_hashes(source, self.algorithm(source))
        same_profile = bool(
            previous
            and previous["summary"].get("import_profile_hash") == hashes["import_profile_hash"]
        )
        download = None
        filename = job["filename"]
        if job["kind"] == "refresh":
            await progress(job, stage="Получение файла")
            conditional = None
            if previous and previous["validator_url"]:
                conditional = SourceDownload(
                    previous["validator_url"],
                    previous["etag"],
                    previous["last_modified"],
                )
            download = await self.download_file(source, path, conditional)
            if download.not_modified:
                if source["adapter"] == "fiztech" and (
                    not conditional or not await self.store.restore_file(previous, path)
                ):
                    download = await self.download_file(source, path, None)
                    if download.not_modified:
                        raise SourceFormatError("Нет принятого оригинала ФИЗТЕХ для ответа 304")
            if download.not_modified:
                if same_profile:
                    await self.store.unchanged(job, source, previous, download, "not_modified")
                    path.unlink(missing_ok=True)
                    return
                if not previous or (
                    source["adapter"] != "fiztech"
                    and not await self.store.restore_file(previous, path)
                ):
                    download = await self.download_file(source, path, None)
                    if download.not_modified:
                        raise SourceFormatError(
                            "Файл недоступен для переобработки после изменения профиля"
                        )
            original_name = download.filename or unquote(
                urlsplit(download.url).path.rsplit("/", 1)[-1]
            )
            if download.not_modified and previous:
                original_name = previous.get("filename") or original_name
            filename = self.safe_name(original_name)
        download_seconds = monotonic() - start
        if not path.is_file():
            raise SourceFormatError("Временный файл не найден")
        sha256 = await asyncio.to_thread(self.digest, path)
        if job["request_sha256"] and sha256 != job["request_sha256"]:
            raise SourceFormatError("Контрольная сумма временного файла изменилась")
        if source["config"].get("parser") == "lotar_xlsx":
            day = lotar_date(filename or "")
            if previous and previous["sha256"] == sha256 and day != previous["price_date"]:
                raise SourceFormatError(
                    "Дата в имени отличается от даты уже принятого файла Лотара"
                )
        if source["config"].get("parser") == "newinex_xlsx":
            # Период и дата файла задаются именем, байты книги могут совпасть.
            hashes = import_hashes(source, f"{self.algorithm(source)}:{filename}")
            same_profile = bool(
                previous
                and previous["summary"].get("import_profile_hash") == hashes["import_profile_hash"]
            )
        if (
            same_profile
            and previous
            and previous["sha256"] == sha256
            and job.get("actor") != "fiztech-reparse"
        ):
            await self.store.unchanged(job, source, previous, download, "unchanged_file")
            path.unlink(missing_ok=True)
            return

        scan = (0, None)
        timeout = self.vi_timeout if source["kind"] == "openapi" else self.timeout

        def checkpoint(processed: int, total: int | None) -> None:
            nonlocal scan
            if monotonic() - start >= timeout:
                raise SourceFormatError("Превышено допустимое время обработки прайса")
            scan = (processed, total)

        await progress(job, stage="Чтение товарных строк")
        parse_start = monotonic()
        context = {**source, "filename": filename}
        if source["adapter"] == "fiztech":
            context.update(
                document_sha256=sha256,
                document_url=download.url
                if download
                else previous.get("source_url")
                if previous and previous["sha256"] == sha256
                else None,
            )
        task = asyncio.create_task(asyncio.to_thread(self.parse, path, context, checkpoint))
        try:
            while not task.done():
                done, _ = await asyncio.wait({task}, timeout=2)
                if not done:
                    processed, total = scan
                    await progress(
                        job,
                        stage="Чтение товарных строк",
                        processed_rows=processed,
                        total_rows=total,
                    )
            parsed = task.result()
        finally:
            if not task.done():
                task.cancel()
        try:
            checkpoint(*scan)
            await progress(job, stage="Публикация каталога", **parsed.counts)
            received = job["received_at"] or datetime.fromtimestamp(path.stat().st_mtime, UTC)
            origin = "website" if download else "archive" if job["received_at"] else "manual"
            await self.store.accept(
                job,
                source,
                parsed,
                ImportFile(path, sha256, path.stat().st_size, filename, download, received, origin),
                {
                    **hashes,
                    "source_revision": source["revision"],
                    "published_on": download.published_on.isoformat()
                    if download and download.published_on
                    else None,
                    "download_seconds": round(download_seconds, 3),
                    "parse_seconds": round(monotonic() - parse_start, 3),
                },
            )
            path.unlink(missing_ok=True)
        finally:
            if hasattr(parsed.rows, "close"):
                parsed.rows.close()
