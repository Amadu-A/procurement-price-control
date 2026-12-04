# app/infrastructure/database/import_store.py
"""Атомарная фиксация результата импорта и ротация принятых файлов."""

from time import monotonic
from uuid import uuid4

from sqlalchemy import func, insert, select, update

from app.application.import_price import ImportFile
from app.application.source_ports import SourceDownload, SourceFormatError, SourcePriceList
from app.infrastructure.database.imports import Publisher, item_key, latest, verify_snapshot
from app.infrastructure.database.jobs import Conflict, JobRepository
from app.infrastructure.database.schema import observations, price_lists, sources
from app.infrastructure.storage import Storage


class ImportStore:
    def __init__(self, jobs: JobRepository, publisher: Publisher, storage: Storage) -> None:
        self.jobs = jobs
        self.publisher = publisher
        self.storage = storage

    async def previous(self, source_id):
        async with self.jobs.engine.connect() as conn:
            return await latest(conn, source_id)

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
            await self.lock_revision(conn, job, source)
            await self.mark_unchanged(conn, job, previous, download, reason)

    async def mark_unchanged(self, conn, job, previous, download, reason) -> None:
        if download:
            await conn.execute(
                update(price_lists)
                .where(price_lists.c.id == previous["id"])
                .values(
                    etag=download.etag,
                    last_modified=download.last_modified,
                    validator_url=download.url,
                )
            )
        summary = {**previous["summary"], reason: True}
        summary.update(
            new_products=0, new_versions=0, new_offers=0, updated_offers=0, changed_prices=0
        )
        await self.jobs.finish(conn, job, summary=summary)

    async def lock_revision(self, conn, job, source) -> None:
        revision = await self.jobs.lock_source(conn, source["id"])
        if revision != source["revision"]:
            raise Conflict(
                "Настройки источника изменились во время импорта. Запустите обновление снова"
            )
        await self.jobs.lock_active(conn, job)

    @staticmethod
    async def retained_identity(conn, source, previous, parsed) -> dict[str, int]:
        if not previous or not source["full_catalog"] or parsed.counts.get("errors"):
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
        incoming = {item_key(row) for row in parsed.rows}
        new_jde = {row["values"].get("jde_number") for row in parsed.rows} - {None, ""}
        retained_codes = len({key for key, _ in rows} & incoming)
        return {
            "unique_ens": retained_codes,
            "unique_items": retained_codes,
            "unique_jde": len(({key for _, key in rows} - {None, ""}) & new_jde),
        }

    async def accept(
        self, job: dict, source: dict, parsed: SourcePriceList, file: ImportFile, report: dict
    ) -> None:
        start = monotonic()
        async with self.jobs.engine.begin() as conn:
            await self.lock_revision(conn, job, source)
            previous = await latest(conn, source["id"])
            duplicate = await conn.scalar(
                select(price_lists.c.id).where(
                    price_lists.c.source_id == source["id"],
                    price_lists.c.sha256 == file.sha256,
                )
            )
            if duplicate:
                if previous["id"] != duplicate:
                    raise SourceFormatError("Этот файл уже вытеснен более новой версией")
                await self.mark_unchanged(conn, job, previous, file.download, "unchanged_file")
                return
            retained = await self.retained_identity(conn, source, previous, parsed)
            verify_snapshot(parsed, source, previous, retained)
            price_id = uuid4()
            if previous:
                await conn.execute(
                    update(price_lists)
                    .where(price_lists.c.id == previous["id"])
                    .values(
                        is_current=False,
                    )
                )
            await conn.execute(
                insert(price_lists).values(
                    id=price_id,
                    source_id=source["id"],
                    job_id=job["id"],
                    sha256=file.sha256,
                    price_date=parsed.price_date,
                    filename=file.filename,
                    size=file.size,
                    source_url=file.download.url
                    if file.download
                    else source["url"]
                    if file.origin == "archive"
                    else None,
                    origin=file.origin,
                    validator_url=file.download.url if file.download else None,
                    received_at=file.received_at,
                    is_current=True,
                    etag=file.download.etag if file.download else None,
                    last_modified=file.download.last_modified if file.download else None,
                    parser_version=parsed.parser_version,
                    summary={},
                )
            )
            metrics = await self.publisher.publish(conn, source, parsed, price_id)
            relative = self.storage.keep(
                file.staged,
                source["id"],
                file.sha256,
                parsed.price_date.isoformat() if parsed.price_date else "undated",
                extension="html" if source["kind"] == "web" else "xlsx",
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
                .values(summary=summary, path=relative, accepted_at=func.clock_timestamp())
            )
            await self.jobs.finish(conn, job, summary=summary)

    async def rotate(self, source_id) -> None:
        async with self.jobs.engine.begin() as conn:
            await conn.scalar(
                select(sources.c.id).where(sources.c.id == source_id).with_for_update()
            )
            rows = (
                await conn.execute(
                    select(price_lists.c.id, price_lists.c.path)
                    .where(
                        price_lists.c.source_id == source_id,
                        price_lists.c.path.is_not(None),
                    )
                    .order_by(price_lists.c.accepted_at.desc(), price_lists.c.id.desc())
                    .offset(2)
                )
            ).all()
            for ident, path in rows:
                self.storage.path(path).unlink(missing_ok=True)
                await conn.execute(
                    update(price_lists)
                    .where(price_lists.c.id == ident)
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
                        .having(func.count() > 2)
                    )
                ).scalars()
            )
