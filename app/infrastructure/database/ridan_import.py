# app/infrastructure/database/ridan_import.py
"""Один цикл проверки сайта и атомарная публикация полного набора согласованных серий."""

import asyncio
from collections.abc import Awaitable, Callable
from copy import deepcopy
from time import monotonic

from app.application.import_price import ImportFile
from app.application.import_profile import import_hashes
from app.application.source_ports import SourceAccessError, SourceDownload, SourceFormatError
from app.domain.catalog import fingerprint
from app.domain.ridan import BASE
from app.infrastructure import storage
from app.infrastructure.database import ridan_state
from app.infrastructure.database.import_store import ImportStore
from app.infrastructure.database.jobs import now
from app.infrastructure.sources.ridan import edition, merge, publication
from app.settings import Settings


class RidanImport:
    def __init__(self, store: ImportStore, settings: Settings):
        self.store = store
        self.settings = settings

    async def execute(
        self, job: dict, source: dict, progress: Callable[..., Awaitable[None]]
    ) -> None:
        start = monotonic()
        await ridan_state.validate(self.store.jobs, job, source)
        previous = await self.store.previous(source["id"])
        baseline = previous["summary"] if previous else {}
        directory = self.store.storage.path("ridan")
        client = publication.Client(self.settings, directory)
        moment = now()
        reports = []
        active = deepcopy(
            source["config"].get("ridan_editions") or baseline.get("ridan_editions", {})
        )
        pending = deepcopy(source["config"].get("ridan_future", {}))
        http_status = None
        if restore := job["parameters"].get("ridan_restore"):
            active.update(restore)
            for key, entry in active.items():
                status = "accepted" if key in restore else "unchanged"
                reports.extend(
                    edition.report(i, status, "Восстановление из архива", entry)
                    for i in entry["files"].values()
                )
        else:
            await progress(job, stage="Ридан · проверка реестра")
            edition.activate(active, pending, reports, moment)
            try:
                items = await asyncio.to_thread(client.discover)
            except (SourceAccessError, SourceFormatError) as exc:
                http_status = exc.http_status
                if not reports:
                    await progress(job, stage="Ридан · ошибка страницы", http_status=http_status)
                    raise
                reports.append(
                    edition.report(
                        dict(key="registry", title="Реестр", url=BASE), "error", str(exc)
                    )
                )
            else:
                http_status = 200
                await progress(job, stage=f"Ридан · сверка публикаций ({len(items)})")
                await asyncio.to_thread(
                    edition.collect, client, items, active, pending, reports, moment
                )
        state = dict(
            series=reports, ridan_editions=active, ridan_future=pending, http_status=http_status
        )
        await progress(job, stage="Ридан · проверка комплекта", **state)
        if not active:
            raise SourceFormatError("Ридан · нет действующих проверенных редакций")
        signature = fingerprint({key: entry["signature"] for key, entry in active.items()})
        hashes = import_hashes(source, merge.VERSION + ":" + signature)
        download = SourceDownload(BASE)
        if previous and baseline.get("import_profile_hash") == hashes["import_profile_hash"]:
            await self.store.unchanged(job, source, previous, download, "unchanged_file")
            return
        staged = self.store.storage.staging(job["id"])
        try:
            parsed = await asyncio.to_thread(edition.read, directory, active, staged)
            digest = await asyncio.to_thread(storage.digest, staged)
            file = ImportFile(
                staged, digest, staged.stat().st_size, "ridan.zip", download, now(), "website"
            )
            await progress(job, stage="Ридан · публикация предложений", **state)
            await self.store.accept(
                job,
                source,
                parsed,
                file,
                dict(
                    **hashes,
                    ridan_editions=active,
                    source_revision=source["revision"],
                    series=reports,
                    restored_from=job["parameters"].get("restored_from"),
                    prepare_seconds=round(monotonic() - start, 3),
                ),
            )
        finally:
            staged.unlink(missing_ok=True)
