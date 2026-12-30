# app/infrastructure/database/cnp_import.py
"""Загрузка CNP. Один реестр на цикл, две независимые транзакции приёмки."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import date, datetime

from sqlalchemy import select

from app.application.import_price import ImportFile
from app.application.import_profile import import_hashes
from app.application.source_ports import SourceAccessError, SourceDownload, SourceFormatError
from app.domain.cnp import RETAIL, SPARES, TITLES, editions
from app.infrastructure.database import cnp_state
from app.infrastructure.database.import_store import ImportStore
from app.infrastructure.database.jobs import now
from app.infrastructure.database.schema import sources
from app.infrastructure.sources.cnp import edition, publication
from app.settings import Settings


def _check_sections(baseline: dict, new: dict) -> None:
    # Серии могут быть переразбиты между выпусками (например, ZW и ZWL).
    # Требуем все прежние разделы и полное покрытие каталога в целом.
    for key in baseline.get("sections", {}):
        if not new["sections"].get(key):
            raise SourceFormatError(f"CNP · опустел раздел {key}")
    if new["product_rows"] < baseline.get("product_rows", 0):
        raise SourceFormatError("CNP · сократился каталог, требуется проверка")


class CnpImport:
    def __init__(self, store: ImportStore, settings: Settings):
        self.store = store
        self.settings = settings

    async def execute(
        self, job: dict, source: dict, progress: Callable[..., Awaitable[None]]
    ) -> None:
        await cnp_state.validate(self.store.jobs, job, source)
        directory = self.store.storage.path("cnp")
        client = publication.Client(self.settings, directory)
        client.source["id"] = source["id"]
        for key in ("respect_robots_txt", "robots_exempt_hosts"):
            if key in source["config"]:
                client.source["config"][key] = source["config"][key]
        code = source["code"]
        moment = now()
        if code == RETAIL:
            await progress(job, stage="CNP · проверка страницы публикаций")
            index = await asyncio.to_thread(client.discover)
            await cnp_state.follow(
                self.store.jobs, job, source, index.get(SPARES, {}), client.errors.get(SPARES, "")
            )
            links = index.get(RETAIL, {})
            failure = client.errors.get(RETAIL)
            config = source["config"]
        else:
            links = job["parameters"]["cnp_links"]
            failure = job["parameters"]["cnp_error"]
            async with self.store.jobs.engine.connect() as conn:
                config = await conn.scalar(
                    select(sources.c.config).where(
                        sources.c.supplier_id == source["supplier_id"], sources.c.code == RETAIL
                    )
                )
        if failure or not links:
            raise SourceFormatError(failure or "CNP · отсутствует раздел " + TITLES[code])
        current, future = editions(links, moment)
        previous = await self.store.previous(source["id"])
        baseline = previous["summary"] if previous else {}
        cache = config.get("cnp_editions", {}).get(code, {})
        prepared, reports = {}, []
        state = dict(series=reports, stamp=current, cnp_editions=prepared)
        for stamp in [*future, *([current] if current else [])]:
            await progress(job, stage=f"CNP · проверка редакции {stamp}", **state)
            item = dict(key=code, title=TITLES[code], stamp=stamp)
            try:
                entry = await asyncio.to_thread(
                    edition.prepare, client, code, stamp, links[stamp], cache.get(stamp, {})
                )
                _check_sections(baseline, entry["counts"])
            except (SourceAccessError, SourceFormatError) as error:
                if stamp == current:
                    await progress(
                        job, stage="CNP · ошибка проверки", http_status=error.http_status, **state
                    )
                    raise
                reports.append(dict(item, status="error", reason=str(error)))
                continue
            prepared[stamp] = entry
            reports.append(
                dict(
                    item,
                    status="pending" if stamp != current else "accepted",
                    count=entry["counts"]["product_rows"],
                    reason=entry["reason"],
                )
            )
        if current not in prepared:
            await progress(job, stage="CNP · нет действующей редакции", **state)
            raise SourceFormatError("CNP · ещё нет вступившего в силу прайса")
        active = prepared[current]
        for stamp in future:
            if stamp in prepared:
                try:
                    _check_sections(active["counts"], prepared[stamp]["counts"])
                except SourceFormatError as exc:
                    next(r for r in reports if r["stamp"] == stamp).update(
                        status="error", reason=str(exc)
                    )
                    del prepared[stamp]
        fmt = "pdf" if code == RETAIL else "xlsx"
        info = active["files"][fmt]
        download = SourceDownload(
            info["url"],
            info["etag"],
            info["last_modified"],
            published_on=date.fromisoformat(current),
        )
        hashes = import_hashes(source, edition.VERSION + ":" + active["signature"])
        if previous and baseline.get("import_profile_hash") == hashes["import_profile_hash"]:
            reports[-1]["status"] = "unchanged"
            await progress(job, stage="CNP · состав и цены не изменились", **state)
            await self.store.unchanged(job, source, previous, download, "unchanged_file")
            return
        await progress(job, stage="CNP · публикация подтверждённых позиций", **state)
        parsed = await asyncio.to_thread(edition.read, directory, active, fmt)
        file = ImportFile(
            directory / (info["sha256"] + "." + fmt),
            info["sha256"],
            info["size"],
            info["filename"],
            download,
            datetime.fromisoformat(info["received_at"]),
            "website",
        )
        await self.store.accept(
            job,
            source,
            parsed,
            file,
            dict(
                **hashes,
                source_revision=source["revision"],
                published_on=current,
                cnp_files=active["files"],
                cnp_report=active["report"],
                series=reports,
            ),
        )
