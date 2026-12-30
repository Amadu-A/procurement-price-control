# app/infrastructure/database/kipa_import.py
"""Согласованное обновление прайса КИПА и восстановление без сети."""

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from app.application.import_price import ImportFile
from app.application.import_profile import import_hashes
from app.application.source_ports import (
    SourceAccessError,
    SourceDownload,
    SourceFormatError,
    SourcePriceList,
)
from app.domain import kipa
from app.domain.completeness import issues
from app.infrastructure.database.import_store import ImportStore
from app.infrastructure.database.jobs import Conflict, JobRepository
from app.infrastructure.database.schema import jobs, observations, price_lists, sources, suppliers
from app.infrastructure.sources import kipa_bundle as bundle
from app.infrastructure.sources.kipa import KipaParser
from app.infrastructure.sources.kipa_web import KipaWeb
from app.infrastructure.storage import digest, safe_name


async def snapshot(conn: AsyncConnection, sid: UUID, price_id: UUID):
    row = (
        (
            await conn.execute(
                select(price_lists).where(
                    price_lists.c.id == price_id,
                    price_lists.c.source_id == sid,
                    price_lists.c.accepted_at.is_not(None),
                    price_lists.c.path.is_not(None),
                )
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row or not row["parser_version"].startswith("kipa-xlsx-"):
        raise Conflict("Не найден принятый оригинал прайса насосов КИПА")
    return row


async def restore(repository: JobRepository, price_id: UUID) -> UUID:
    """Повторный разбор сохранённого комплекта или сводной книги в штатном worker."""
    async with repository.engine.begin() as conn:
        source = (
            (
                await conn.execute(
                    select(sources)
                    .join(price_lists)
                    .where(price_lists.c.id == price_id)
                    .with_for_update(of=sources)
                )
            )
            .mappings()
            .one_or_none()
        )
        if not source or not kipa.matches(source):
            raise Conflict("Прайс не относится к насосам КИПА")
        await snapshot(conn, source["id"], price_id)
        if await conn.scalar(
            select(jobs.c.id).where(
                jobs.c.source_id == source["id"], jobs.c.status.in_(("running", "queued"))
            )
        ):
            raise Conflict("Уже выполняется обновление КИПА")
        ident = uuid4()
        await repository.queue_job(conn, ident, source["id"], "kipa-restore", source=source)
        await conn.execute(
            update(jobs)
            .where(jobs.c.id == ident)
            .values(parameters=jobs.c.parameters.concat(dict(kipa_restore=str(price_id))))
        )
        return ident


async def check_edition(
    conn: AsyncConnection, source: dict, previous: dict, document: SourcePriceList, manifest: dict
) -> None:
    """Под блокировкой источника сравниваем состав каждой серии, в том числе со старым v1."""
    old = previous["summary"].get("kipa") or {}
    before = old.get("edition") or bundle.edition(previous["filename"])
    after = manifest["edition"]
    if before and after and tuple(map(int, after.split("-"))) < tuple(map(int, before.split("-"))):
        links = ", ".join(
            item["url"].partition("?")[0] for item in manifest["files"].values() if item["url"]
        )
        raise SourceFormatError(f"КИПА · редакция {after} старше действующей {before}. {links}")
    keys = await conn.scalars(
        select(observations.c.source_item_key).where(
            observations.c.price_list_id == previous["id"], observations.c.is_primary
        )
    )
    current = {row["source_key"] for row in document.rows if row["primary"]}
    counts, retained = Counter(), Counter()
    for key in keys:
        series = "МНВН" if key.startswith("МНВН") else key[:3]
        counts[series] += 1
        retained[series] += int(key in current)
    for series, total in counts.items():
        new = document.counts["kipa_series"].get(series, 0)
        if issues(
            {"unique_items": new},
            {"unique_items": total},
            source["config"],
            {"unique_items": retained[series]},
        ):
            raise SourceFormatError(
                f"КИПА · {series} · было {total}, получено {new}, совпало {retained[series]}. Предыдущий прайс оставлен действующим"
            )


class KipaImport:
    def __init__(self, store: ImportStore, parser: KipaParser, web: KipaWeb):
        self.store = store
        self.parser = parser
        self.web = web

    async def execute(
        self, job: dict, source: dict, progress: Callable[..., Awaitable[None]]
    ) -> None:
        params = job["parameters"]
        restore_id = params.get("kipa_restore")
        online = not restore_id and job["kind"] == "refresh"
        if source["revision"] != params.get("kipa_revision") or (online and not source["enabled"]):
            raise Conflict("Изменились параметры источника КИПА")
        async with self.store.jobs.engine.connect() as conn:
            if not await conn.scalar(
                select(suppliers.c.id).where(
                    suppliers.c.id == source["supplier_id"],
                    suppliers.c.inn == "5047257410",
                    suppliers.c.kpp == "504701001",
                    suppliers.c.archived_at.is_(None),
                )
            ):
                raise Conflict("Проверьте реквизиты поставщика насосов КИПА")
            original = await snapshot(conn, source["id"], UUID(restore_id)) if restore_id else None

        async def report(**values):
            await progress(job, **values)

        stage = self.store.storage.staging(job["id"])
        start = monotonic()
        with TemporaryDirectory(dir=stage.parent) as temp:
            folder = Path(temp)
            path = stage if job["kind"] == "upload" else folder / "original"
            try:
                await report(stage="КИПА · проверка комплекта")
                document, file = await self._prepare(job, source, original, folder, path, report)
                await report(stage="КИПА · публикация", **dict(document.counts, series=None))
                await self.store.accept(
                    job,
                    source,
                    document,
                    file,
                    dict(
                        **import_hashes(source, document.parser_version),
                        source_revision=source["revision"],
                        restored_from=restore_id,
                        kipa=document.counts["kipa"],
                        prepare_seconds=round(monotonic() - start, 3),
                    ),
                )
            except (SourceAccessError, SourceFormatError) as error:
                await report(stage="КИПА · комплект не принят", http_status=error.http_status)
                raise
            if path == stage:
                path.unlink(missing_ok=True)

    async def _prepare(self, job, source, original, folder, path, report):
        download = None
        name = job["filename"]
        manifest = None
        if original:
            if not await self.store.restore_file(original, path):
                raise SourceFormatError("Не совпадает контрольная сумма оригинала КИПА")
            name = original["filename"]
            if name.lower().endswith(".zip"):
                manifest = original["summary"]["kipa"]
                await asyncio.to_thread(
                    bundle.unpack, path, folder, manifest, self.web.settings.upload_max_bytes
                )
        elif job["kind"] == "refresh":
            manifest = await self.web.download(source, folder, report)
            name = f"KIPA_{manifest['edition']}.zip"
            download = SourceDownload(manifest["url"])
            await asyncio.to_thread(bundle.save, path, folder, manifest)
        if not path.is_file():
            raise SourceFormatError("Нет исходного файла КИПА")
        sha = await asyncio.to_thread(digest, path)
        if job["request_sha256"] and job["request_sha256"] != sha:
            raise SourceFormatError("Изменилась контрольная сумма сводной книги КИПА")
        size = path.stat().st_size
        received = job["received_at"] or datetime.now(UTC)
        origin = (
            "website" if download else "archive" if original or job["received_at"] else "manual"
        )
        file = ImportFile(path, sha, size, safe_name(name), download, received, origin)
        deadline = monotonic() + self.web.settings.job_timeout_seconds

        def checkpoint(*_):
            if monotonic() > deadline:
                raise SourceFormatError("Превышено время разбора прайса КИПА")

        if manifest:
            parts = {}
            for code in kipa.PARTS:
                await report(stage=f"КИПА · разбор {code}", series=code)
                try:
                    parts[code] = await asyncio.to_thread(
                        self.parser.parse_configured,
                        folder / f"{code}.xlsx",
                        {"kipa_part": code},
                        checkpoint,
                    )
                except SourceFormatError as exc:
                    url = manifest["files"][code]["url"].partition("?")[0]
                    raise SourceFormatError(
                        f"КИПА · {code} · {url} · {exc}", 200 if download else None
                    ) from exc
            document = self.parser.combine(parts)
        else:
            manifest = bundle.manual(name, sha, size)
            document = await asyncio.to_thread(self.parser.parse_configured, path, {}, checkpoint)
        bundle.attach(document, manifest)
        return document, file
