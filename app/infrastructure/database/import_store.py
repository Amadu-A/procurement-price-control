# app/infrastructure/database/import_store.py
"""Атомарная фиксация результата импорта и ротация принятых файлов."""

import asyncio
import shutil
from pathlib import Path
from time import monotonic
from uuid import UUID, uuid4

from sqlalchemy import delete, func, insert, select, update

from app.application.import_price import ImportFile
from app.application.source_ports import SourceDownload, SourceFormatError, SourcePriceList
from app.domain import kipa
from app.domain.xlsx_profile import KFLEX_PROFILE
from app.infrastructure.database.characteristics import (
    refresh_missing_supplements,
    refresh_products,
)
from app.infrastructure.database.fiztech import saved
from app.infrastructure.database.imports import Publisher, item_key, latest, verify_snapshot
from app.infrastructure.database.jobs import Conflict, JobRepository
from app.infrastructure.database.ldrf_snapshot import previous_ldrf, verify_ldrf
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.rashwork_offers import CATALOG
from app.infrastructure.database.schema import (
    jobs,
    listing_pages,
    observations,
    offers,
    price_lists,
    source_conflicts,
    sources,
)
from app.infrastructure.storage import Storage, digest


class ImportStore:
    def __init__(self, jobs: JobRepository, publisher: Publisher, storage: Storage) -> None:
        self.jobs = jobs
        self.publisher = publisher
        self.storage = storage
        self.vi_sync_enabled = False

    async def previous(self, source_id):
        async with self.jobs.engine.connect() as conn:
            return await latest(conn, source_id)

    async def restore_file(self, previous: dict, target: Path) -> bool:
        if not previous["path"]:
            return False

        def copy_verified() -> bool:
            source = self.storage.path(previous["path"])
            if not source.is_file() or digest(source) != previous["sha256"]:
                return False
            shutil.copyfile(source, target)
            return True

        return await asyncio.to_thread(copy_verified)

    async def finish(self, job, *, summary=None, error=None):
        async with self.jobs.engine.begin() as conn:
            await self.jobs.finish(conn, job, summary=summary, error=error)

    async def unchanged(
        self,
        job: dict,
        source: dict,
        previous: dict,
        download: SourceDownload | None,
        reason: str,
    ) -> None:
        async with self.jobs.engine.begin() as conn:
            if source["config"].get("parser") in {CATALOG, KFLEX_PROFILE}:
                await catalog_lock(conn)
            await self.lock_revision(conn, job, source)
            if source["adapter"] == "fiztech" and reason == "unchanged_file":
                path = await asyncio.to_thread(
                    self.storage.keep,
                    self.storage.staging(job["id"]),
                    source["id"],
                    previous["sha256"],
                    "undated",
                    extension="pdf",
                    previous_path=previous["path"],
                )
                if not previous["path"]:
                    await conn.execute(
                        update(price_lists)
                        .where(price_lists.c.id == previous["id"])
                        .values(path=path, removed_at=None)
                    )
            await self.mark_unchanged(conn, job, source, previous, download, reason)

    async def mark_unchanged(
        self, conn, job, source, previous, download, reason, *, listing_counts=None
    ) -> None:
        snapshot = dict(previous["summary"])
        if download:
            if download.published_on:
                snapshot["latest_published_on"] = self.publication_date(previous, download)
            await conn.execute(
                update(price_lists)
                .where(price_lists.c.id == previous["id"])
                .values(
                    etag=download.etag,
                    last_modified=download.last_modified,
                    validator_url=download.url,
                    summary=snapshot,
                )
            )
        summary = {**snapshot, reason: True}
        if source["adapter"] == "fiztech" and job["actor"] == "fiztech-reparse":
            # Повторный разбор того же издания может обновить представление
            # параметров. Принятые строки, версии и связи при этом не меняются.
            ids = await conn.scalars(
                select(offers.c.product_id)
                .distinct()
                .where(
                    offers.c.source_id == source["id"], offers.c.is_available_in_source.is_(True)
                )
            )
            refreshed = await refresh_products(conn, ids.all())
            summary["refreshed_characteristics"] = refreshed["updated"]
        if listing_counts is not None:
            # Последний пропуск мог оказаться разделом без товаров. Даже при
            # прежнем JSONL оцениваем полноту по текущему проходу.
            summary.update(listing_counts, index_changes=0, reassigned_offers=0)
            await self.clear_listings(conn, job, summary)
        if source["config"].get("parser") in {CATALOG, KFLEX_PROFILE}:
            summary["refreshed_characteristics"] = await refresh_missing_supplements(
                conn, previous["id"], source["config"]["parser"]
            )
        summary.update(
            new_products=0,
            new_versions=0,
            new_offers=0,
            updated_offers=0,
            changed_prices=0,
            changed_items=0,
            price_changes=0,
            disabled_items=0,
            merged_products=0,
        )
        await self.finish_xml(conn, job, source, summary)

    async def finish_xml(self, conn, job, source, summary):
        if self.vi_sync_enabled and source["adapter"] == "vi_openapi" and job["kind"] == "refresh":
            from app.infrastructure.database.vi_queue import register

            try:
                async with conn.begin_nested():
                    cycle = await register(conn, source, job["id"])
                summary = dict(summary, products_cycle=str(cycle))
            except Exception as exc:
                summary = dict(
                    summary,
                    products_error="XML обновлён, дополнение не завершено · " + type(exc).__name__,
                )
        await self.jobs.finish(conn, job, summary=summary)

    @staticmethod
    async def clear_listings(conn, job, summary):
        """При неполной публикации сохраняем страницы последнего прохода для продолжения."""
        obsolete = select(jobs.c.id).where(jobs.c.source_id == job["source_id"])
        if summary.get("incomplete"):
            obsolete = obsolete.where(jobs.c.id != job["id"])
        await conn.execute(delete(listing_pages).where(listing_pages.c.job_id.in_(obsolete)))

    @staticmethod
    def publication_date(previous, download: SourceDownload | None) -> str | None:
        summary = previous["summary"] if previous else {}
        accepted = summary.get("latest_published_on") or summary.get("published_on")
        if download and download.published_on:
            published = download.published_on.isoformat()
            if accepted and published < accepted:
                raise SourceFormatError("Дата публикации прайса раньше действующей версии")
            return published
        return accepted

    async def lock_revision(self, conn, job, source) -> None:
        revision = await self.jobs.lock_source(conn, source["id"])
        if revision != source["revision"]:
            raise Conflict(
                "Настройки источника изменились во время импорта. Запустите обновление снова"
            )
        await self.jobs.lock_active(conn, job)

    @staticmethod
    async def retained_identity(conn, previous, parsed) -> dict[str, int]:
        if not previous or parsed.counts.get("errors"):
            return {}
        jde = observations.c.original_payload["jde_number"].astext
        rows = (
            (
                await conn.execute(
                    select(observations.c.source_item_key, jde).where(
                        observations.c.price_list_id == previous["id"],
                        observations.c.is_primary.is_(True),
                    )
                )
            )
            .tuples()
            .all()
        )
        rows.extend(
            (key, None)
            for key in await conn.scalars(
                select(source_conflicts.c.source_item_key).where(
                    source_conflicts.c.price_list_id == previous["id"],
                    source_conflicts.c.decision.is_(None),
                )
            )
        )
        incoming, new_jde = set(), set()
        for row in parsed.rows:
            incoming.add(item_key(row))
            if jde_number := row["values"].get("jde_number"):
                new_jde.add(jde_number)
        retained_codes = len({key for key, _ in rows} & incoming)
        return {
            "unique_ens": retained_codes,
            "unique_items": retained_codes,
            "unique_jde": len(({key for _, key in rows} - {None, ""}) & new_jde),
            "previous_items": len(rows),
        }

    @staticmethod
    async def verify_reprocessed_keys(conn, previous: dict, parsed: SourcePriceList) -> None:
        saved = (
            await conn.execute(
                select(
                    observations.c.sheet_name,
                    observations.c.row_number,
                    observations.c.source_item_key,
                ).where(observations.c.price_list_id == previous["id"])
            )
        ).all()
        current = {(row["sheet"], row["row"]): item_key(row) for row in parsed.rows}
        if any(current.get((sheet, number)) != key for sheet, number, key in saved):
            raise SourceFormatError(
                "Новый профиль меняет ключи или теряет ранее принятые строки файла"
            )

    async def accept(
        self, job: dict, source: dict, parsed: SourcePriceList, file: ImportFile, report: dict
    ) -> None:
        start = monotonic()
        async with self.jobs.engine.begin() as conn:
            await catalog_lock(conn)
            await self.lock_revision(conn, job, source)
            previous = await latest(conn, source["id"])
            prior_sha = await conn.scalar(
                select(price_lists.c.id)
                .where(
                    price_lists.c.source_id == source["id"],
                    price_lists.c.sha256 == file.sha256,
                )
                .limit(1)
            )
            same_file = bool(previous and previous["sha256"] == file.sha256)
            listing = source["config"].get("listing")
            report["latest_published_on"] = self.publication_date(previous, file.download)
            if same_file and not report.get("published_on"):
                report["published_on"] = previous["summary"].get("published_on")
            rollback = False
            ldrf = source.get("adapter") == "ldrf"
            if ldrf:
                # Тот же ассортимент может вернуться после одного или нескольких изменений.
                prior_sha = None
                rollback = job["actor"] == "ldrf-rollback"
                if rollback:
                    target = await previous_ldrf(
                        conn, source["id"], UUID(job["parameters"]["ldrf_rollback"]), file.sha256
                    )
                elif (
                    previous
                    and previous["summary"].get("semantic_sha256")
                    == parsed.counts["semantic_sha256"]
                ):
                    same_file = True
            if source["adapter"] == "fiztech" and previous:
                rollback = job["actor"] == "fiztech-rollback"
                if rollback or job["actor"] == "fiztech-reparse":
                    target = await saved(conn, source["id"], rollback)
                    if (
                        not target
                        or target["sha256"] != file.sha256
                        or file.sha256 != job["request_sha256"]
                    ):
                        raise SourceFormatError("Выбранный оригинал ФИЗТЕХ уже сменился")
                    report["restored_from"] = str(target["id"])
                    if rollback:
                        report["rolled_back_from_sha256"] = previous["sha256"]
                        report["published_on"] = target["summary"].get("published_on")
                        report["latest_published_on"] = target["summary"].get("latest_published_on")
                        for row in parsed.rows:
                            row["raw"]["document_url"] = target["source_url"]
                elif previous["summary"].get("rolled_back_from_sha256") == file.sha256:
                    # Разрешённый возврат к снимку, снятому ручным откатом.
                    prior_sha = None
                if not rollback and parsed.counts["edition"] < previous["summary"].get(
                    "edition", ""
                ):
                    raise SourceFormatError("Редакция ФИЗТЕХ старше принятого прайса")
            if source["adapter"] == "metallservis":
                # Возврат прежнего состава у поставщика допустим с контролем даты и покрытия.
                prior_sha = None
                if ident := job["parameters"].get("metallservis_restore"):
                    from app.infrastructure.database.metallservis_import import _snapshot

                    target = await _snapshot(conn, source["id"], UUID(ident))
                    if target["sha256"] != file.sha256:
                        raise SourceFormatError("Изменился архив для восстановления")
                    rollback = True
            if kipa.matches(source):
                from app.infrastructure.database.kipa_import import check_edition, snapshot

                if ident := job["parameters"].get("kipa_restore"):
                    target = await snapshot(conn, source["id"], UUID(ident))
                    if target["sha256"] != file.sha256:
                        raise SourceFormatError("Изменился комплект для восстановления КИПА")
                    rollback = True
                elif previous:
                    await check_edition(conn, source, previous, parsed, report["kipa"])
                    if job["kind"] == "refresh" and previous["summary"].get("restored_from"):
                        prior_sha = None
            if prior_sha and not same_file and not rollback:
                raise SourceFormatError("Этот файл уже вытеснен более новой версией")
            if (
                same_file
                and previous["summary"].get("import_profile_hash") == report["import_profile_hash"]
            ):
                await self.mark_unchanged(
                    conn,
                    job,
                    source,
                    previous,
                    file.download,
                    "unchanged_file",
                    listing_counts=parsed.counts if listing else None,
                )
                return
            if ldrf:
                approved = (
                    job["actor"] == "ldrf-accept" and job["parameters"].get("ldrf_approved") is True
                )
                retained = await verify_ldrf(
                    conn, source, parsed, previous, approved=rollback or approved
                )
            else:
                retained = {} if listing else await self.retained_identity(conn, previous, parsed)
            if same_file:
                await self.verify_reprocessed_keys(conn, previous, parsed)
            elif previous and (old_key := previous["summary"].get("key_profile_hash")):
                if old_key != report["key_profile_hash"] and retained.get(
                    "unique_items"
                ) != retained.get("previous_items"):
                    raise SourceFormatError(
                        "Новые правила ключей меняют существующий ассортимент источника"
                    )
            if not ldrf and not (
                rollback and (source["adapter"] == "metallservis" or kipa.matches(source))
            ):
                verify_snapshot(parsed, source, previous, retained)
            price_id = uuid4()
            original = previous if same_file else target if rollback else {}
            validator = {
                "validator_url": original.get("validator_url"),
                "etag": original.get("etag"),
                "last_modified": original.get("last_modified"),
            }
            source_url = original.get(
                "source_url", source["url"] if file.origin == "archive" else None
            )
            if file.download:
                source_url = file.download.url
                validator = {
                    "validator_url": file.download.url,
                    "etag": file.download.etag,
                    "last_modified": file.download.last_modified,
                }
            await conn.execute(
                insert(price_lists).values(
                    id=price_id,
                    source_id=source["id"],
                    job_id=job["id"],
                    sha256=file.sha256,
                    price_date=parsed.price_date,
                    filename=file.filename,
                    size=file.size,
                    source_url=source_url,
                    origin=original.get("origin", file.origin),
                    received_at=original.get("received_at", file.received_at),
                    is_current=False,
                    parser_version=parsed.parser_version,
                    summary={},
                    **validator,
                )
            )
            metrics = await self.publisher.publish(
                conn, source, parsed, price_id, previous["id"] if previous else None
            )
            if previous:
                await conn.execute(
                    update(price_lists)
                    .where(price_lists.c.id == previous["id"])
                    .values(is_current=False)
                )
            relative = await asyncio.to_thread(
                self.storage.keep,
                file.staged,
                source["id"],
                file.sha256,
                parsed.price_date.isoformat() if parsed.price_date else "undated",
                extension="html"
                if source["kind"] == "web" and not listing
                else parsed.counts.get("file_format", "xlsx"),
                previous_path=previous["path"] if same_file else None,
            )
            summary = {
                **metrics,
                **report,
                "sha256": file.sha256,
                "price_date": parsed.price_date.isoformat() if parsed.price_date else None,
                "filename": file.filename,
                "price_list_id": str(price_id),
                "publish_seconds": round(monotonic() - start, 3),
                "retained_identifiers": retained,
            }
            await conn.execute(
                update(price_lists)
                .where(price_lists.c.id == price_id)
                .values(
                    is_current=True,
                    summary=summary,
                    path=relative,
                    accepted_at=func.clock_timestamp(),
                )
            )
            if listing:
                await self.clear_listings(conn, job, summary)
            await self.finish_xml(conn, job, source, summary)

    async def rotate(self, source_id) -> None:
        async with self.jobs.engine.begin() as conn:
            await conn.scalar(
                select(sources.c.id).where(sources.c.id == source_id).with_for_update()
            )
            rows = (
                await conn.execute(
                    select(price_lists.c.path)
                    .where(
                        price_lists.c.source_id == source_id,
                        price_lists.c.path.is_not(None),
                    )
                    .group_by(price_lists.c.path)
                    .order_by(func.max(price_lists.c.accepted_at).desc(), price_lists.c.path)
                    .offset(2)
                )
            ).all()
            for (path,) in rows:
                self.storage.path(path).unlink(missing_ok=True)
                await conn.execute(
                    update(price_lists)
                    .where(price_lists.c.source_id == source_id, price_lists.c.path == path)
                    .values(
                        path=None,
                        removed_at=func.now(),
                    )
                )

    async def sources_to_rotate(self) -> list:
        async with self.jobs.engine.connect() as conn:
            return list(
                (
                    await conn.execute(
                        select(price_lists.c.source_id)
                        .where(
                            price_lists.c.path.is_not(None),
                        )
                        .group_by(price_lists.c.source_id)
                        .having(func.count(func.distinct(price_lists.c.path)) > 2)
                    )
                ).scalars()
            )
