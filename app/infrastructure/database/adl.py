# app/infrastructure/database/adl.py
"""Задание АДЛ. Независимая приёмка оригиналов и атомарная смена действующих цен."""

import asyncio
import json
import shutil
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from sqlalchemy import func, insert, literal, select, update
from sqlalchemy.exc import SQLAlchemyError

from app.application.source_ports import SourceAccessError, SourceFormatError, SourcePriceList
from app.domain.adl_matching import candidate_index, candidates, reconcile
from app.domain.adl_offers import offer
from app.domain.catalog import fingerprint
from app.infrastructure.database.currencies import rate_for, today
from app.infrastructure.database.imports import latest
from app.infrastructure.database.jobs import Conflict, log
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.schema import adl_files as files
from app.infrastructure.database.schema import jobs, observations, offers, price_lists, sources
from app.infrastructure.sources.adl.parser import parse
from app.infrastructure.sources.adl.publication import AdlClient, plan
from app.infrastructure.storage import digest

VERSION = "adl-v2-model"
CURRENT = "Цены актуальны. Обновлений на сайте нет"


def _records(path: Path, item: dict, settings) -> list:
    records = []
    for row in parse(path, settings, format=Path(item["filename"]).suffix):
        row["file"] = item["filename"]
        row["line_id"] = fingerprint(
            [
                row.get(k)
                for k in (
                    "file",
                    "page",
                    "code",
                    "name",
                    "sku",
                    "sheet",
                    "price_cell",
                    "y",
                    "unit",
                    "quantity",
                    "net",
                )
            ]
        )
        records.append(row)
    if not any(r.get("net") is not None or r["status"] == "request" for r in records):
        raise SourceFormatError("В серии АДЛ нет распознанных цен")
    return json.loads(json.dumps(records, ensure_ascii=False, default=str))


def source_record(row: dict) -> dict:
    """Исходные поля без оформления заголовка. Отпечаток наблюдения остаётся прежним."""
    if "pdf_section" in row:
        return {k: v for k, v in row.items() if k != "pdf_section"}
    if "item_display" not in row:
        return row
    raw = row.copy()
    raw["display"] = raw.pop("item_display")
    return raw


def _collect(documents: dict, rate: dict | None, day):
    bases, promos, removed = [], [], []
    for key, doc in documents.items():
        item = doc["item"]
        for raw in doc["records"]:
            line = raw["line_id"]
            if raw.get("skip") or line in item.get("ended", []):
                removed.append(
                    dict(series=key, line_id=line, reason=raw.get("skip") or "Акция завершена")
                )
                continue
            row = {
                **raw,
                "series": key,
                "stamp": item["stamp"],
                "url": item["url"],
                "sha256": doc["sha256"],
                "received_at": doc["received_at"].isoformat(),
            }
            if "page" in row:
                row["suspended"] = item.get("suspended", False)
                row["manual_key"] = item.get("bindings", {}).get(line)
                promos.append(row)
            else:
                bases.append(row)
    index = candidate_index(bases)
    matches = {r["code"]: len(candidates(r, index)) for r in promos if r.get("code")}
    products, issues = reconcile(bases, promos)
    data = []
    for i, product in enumerate(products, 1):
        r = offer(product, i, rate, day)
        r["raw"]["valuation_day"] = day.isoformat()
        r["raw"]["signature"] = fingerprint(
            [
                [source_record(b) for b in product["bases"]],
                [source_record(p) for p in product["promos"]],
            ]
        )
        data.append(r)
        terms = r["raw"]["source_terms"]
        if "конфликт" in terms["warning"].lower() or "ниже акционной" in terms["warning"]:
            issues.append(
                dict(name=r["values"]["name"], reason=terms["warning"], candidates=[product["key"]])
            )
    counts = dict(
        product_rows=len(data),
        priced_rows=sum(bool(r["values"]["retail_price"]) for r in data),
        unique_items=len(data),
        base_rows=len(bases),
        promo_rows=len(promos),
        excluded_rows=len(removed),
        promo_links=sum(len(p["promos"]) for p in products if p["base"]),
        promo_matched=sum(bool(p["promos"]) for p in products if p["base"]),
        promo_only=sum(not p["base"] for p in products),
        promo_active=sum(
            bool((r["raw"]["source_terms"]["chosen"] or {}).get("page")) for r in data
        ),
        candidates_by_count={str(k): v for k, v in Counter(matches.values()).items()},
        review=len(issues),
        review_reasons=dict(Counter(r["reason"] for r in issues)),
        review_pdf=sum(bool(i.get("page")) for i in issues),
        rate=rate,
    )
    return SourcePriceList(None, data, [], counts, issues, VERSION)


def _check_shape(previous: dict, records: list):
    old = previous["records"]
    sheets = {r["sheet"] for r in old if "sheet" in r}
    if sheets - {r.get("sheet") for r in records}:
        raise SourceFormatError("Исчез товарный лист. Проверьте полноту новой книги АДЛ")
    if len(records) * 2 < len(old):
        raise SourceFormatError(
            "Число строк АДЛ уменьшилось более чем вдвое. Проверьте полноту серии"
        )


def _manual(item: dict, cmd: dict, records: list) -> dict:
    line = cmd["line_id"]
    target = cmd["target"]
    if not any(r["line_id"] == line and "page" in r for r in records):
        raise SourceFormatError("Не найдена строка действующей кампании АДЛ")
    bindings = dict(item.get("bindings", {}))
    ended = set(item.get("ended", []))
    action = cmd["action"]
    if action == "end":
        ended.add(line)
    else:
        ended.discard(line)
        if action == "bind":
            bindings[line] = target
        else:
            bindings.pop(line, None)
    return {**item, "bindings": bindings, "ended": sorted(ended)}


class AdlImport:
    def __init__(self, store, http, settings):
        self.store = store
        self.storage = store.storage
        self.jobs = store.jobs
        self.engine = self.jobs.engine
        self.http = http
        self.settings = settings

    async def rate(self):
        async with self.engine.connect() as conn:
            return await rate_for(conn, today())

    async def _current(self, source_id, *, records=False):
        stmt = (
            select(files)
            if records
            else select(
                files.c.id,
                files.c.series,
                files.c.item,
                files.c.path,
                files.c.sha256,
                files.c.received_at,
            )
        )
        async with self.engine.connect() as conn:
            data = (
                await conn.execute(stmt.where(files.c.source_id == source_id, files.c.is_current))
            ).mappings()
            return {r["series"]: dict(r) for r in data}

    def _index(self, docs):
        return {
            key: {
                **r["item"],
                "missing_original": not r["path"] or not self.storage.path(r["path"]).is_file(),
            }
            for key, r in docs.items()
        }

    async def accepted(self, source_id: UUID) -> dict:
        return self._index(await self._current(source_id))

    async def report(self):
        async with self.engine.connect() as conn:
            source = (
                (await conn.execute(select(sources).where(sources.c.adapter == "adl")))
                .mappings()
                .one()
            )
            ident = source["id"]
            last = await latest(conn, ident)
            run = (
                await conn.execute(
                    select(jobs.c.progress)
                    .where(jobs.c.source_id == ident)
                    .order_by(jobs.c.created_at.desc())
                    .limit(1)
                )
            ).scalar()
        docs = await self._current(ident)
        return dict(
            supplier_id=source["supplier_id"],
            source_id=ident,
            next_refresh_at=source["next_refresh_at"],
            files={k: {**v["item"], "sha256": v["sha256"], "id": v["id"]} for k, v in docs.items()},
            summary=last["summary"] if last else {},
            last_check=run,
        )

    async def enqueue(self, action, series=None, line_id=None, target=None):
        async with self.engine.begin() as conn:
            source = (
                (
                    await conn.execute(
                        select(sources).where(sources.c.adapter == "adl").with_for_update()
                    )
                )
                .mappings()
                .one()
            )
            ident = source["id"]
            if not source["enabled"]:
                raise Conflict("Источник АДЛ отключён")
            current = await conn.scalar(
                select(jobs.c.id).where(
                    jobs.c.source_id == ident, jobs.c.status.in_(("queued", "running"))
                )
            )
            if current:
                if action == "refresh":
                    return current
                raise Conflict("Дождитесь завершения задания АДЛ")
            if action not in {"refresh", "resume", "force", "rollback", "end", "bind", "unbind"}:
                raise Conflict("Неизвестная операция АДЛ")
            if action not in {"refresh", "resume"} and not series:
                raise Conflict("Укажите ключ серии или имя файла из отчёта adl report")
            if action == "bind" and not await conn.scalar(
                select(offers.c.id).where(
                    offers.c.source_id == ident,
                    offers.c.source_item_key == target,
                    offers.c.is_available_in_source,
                )
            ):
                raise Conflict("Не найдено активное предложение АДЛ для привязки")
            job_id = uuid4()
            await self.jobs.queue_job(conn, job_id, ident, "adl-" + action)
            await conn.execute(
                update(jobs)
                .where(jobs.c.id == job_id)
                .values(
                    parameters=dict(
                        action=action,
                        series=series,
                        line_id=line_id,
                        target=target,
                        retry_revision=source["revision"],
                    )
                )
            )
            return job_id

    async def stage(self, job, source, key, item, path, sha, records):
        """Отдельная транзакция на проверенный файл. Смена активных ссылок только вместе с ценами."""
        target = await asyncio.to_thread(
            self.storage.keep,
            path,
            source["id"],
            sha,
            "adl",
            extension=Path(item["filename"]).suffix[1:].lower(),
        )
        values = dict(
            id=uuid4(),
            job_id=job["id"],
            source_id=source["id"],
            series=key,
            path=target,
            sha256=sha,
            records=records,
            received_at=datetime.now(UTC),
            item=item,
        )
        async with self.engine.begin() as conn:
            await self.store.lock_revision(conn, job, source)
            await conn.execute(insert(files).values(**values))
        return values

    async def _restore(self, source, key, current):
        async with self.engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        select(files)
                        .where(
                            files.c.source_id == source["id"],
                            files.c.series == key,
                            files.c.accepted_at.is_not(None),
                            files.c.path.is_not(None),
                            files.c.sha256 != current["sha256"],
                        )
                        .order_by(files.c.accepted_at.desc())
                        .limit(1)
                    )
                )
                .mappings()
                .first()
            )
        if not row:
            raise SourceFormatError("Второй принятый оригинал этой серии АДЛ ещё не сохранён")
        path = self.storage.path(row["path"])
        if not path.is_file() or await asyncio.to_thread(digest, path) != row["sha256"]:
            raise SourceFormatError("Не подтверждён хеш предыдущего прайса АДЛ")
        return row, path

    async def _steps(self, client, job, old, report):
        cmd = job["parameters"]
        action = cmd.get("action", "refresh")
        name = job.get("filename") or cmd.get("series")
        index = self._index(old)
        if action in ("rollback", "bind", "end", "unbind"):
            steps = [dict(key=k, item=v, action=action, reason="") for k, v in index.items()]
        else:
            report["html_requests"] = 1
            found = await asyncio.to_thread(client.listing)
            steps = plan(found, index)
        if name:
            steps = [
                s
                for s in steps
                if name == s["key"] or name.casefold() == s["item"]["filename"].casefold()
            ]
            if len(steps) != 1:
                raise SourceFormatError(
                    "Не удалось однозначно определить серию по ключу или имени файла АДЛ"
                )
            if steps[0]["action"] == "unchanged":
                steps[0]["action"] = "download"
            if job.get("filename") and steps[0]["action"] != "download":
                raise SourceFormatError("Дата загружаемой серии АДЛ не подтверждена")
        return steps

    async def _resume(self, source, key, item, path):
        """Повтор незавершённой первичной публикации из уже скачанного файла."""
        async with self.engine.connect() as conn:
            saved = (
                await conn.execute(
                    select(files.c.path, files.c.sha256)
                    .join(jobs, jobs.c.id == files.c.job_id)
                    .where(
                        files.c.source_id == source["id"],
                        files.c.series == key,
                        files.c.path.is_not(None),
                        files.c.accepted_at.is_(None),
                        files.c.item["stamp"].astext == item["stamp"],
                        files.c.item["url"].astext == item["url"],
                        jobs.c.kind == "refresh",
                        jobs.c.actor.in_(
                            ("bootstrap", "adl-refresh", "adl-resume", "operator", "scheduler")
                        ),
                        jobs.c.status == "failed",
                    )
                    .order_by(files.c.created_at.desc())
                    .limit(1)
                )
            ).first()
        if not saved:
            return None
        original = self.storage.path(saved.path)
        if not original.is_file():
            return None
        await asyncio.to_thread(shutil.copyfile, original, path)
        if await asyncio.to_thread(digest, path) != saved.sha256:
            raise SourceFormatError("Не совпадает SHA-256 ранее полученного оригинала АДЛ")
        return saved.sha256

    async def _download(self, client, job, source, step, old, temp, report):
        key, item = step["key"], dict(step["item"])
        path = temp / ("item" + Path(item["filename"]).suffix)
        restored = None
        if key not in old and job["parameters"].get("action") == "resume":
            restored = await self._resume(source, key, item, path)
        if restored:
            await asyncio.to_thread(client.validate, path, item)
            sha = restored
            report["restored"] = report.get("restored", 0) + 1
        elif job.get("filename"):
            path = self.storage.staging(job["id"])
            await asyncio.to_thread(client.validate, path, item)
            sha = await asyncio.to_thread(digest, path)
            if job.get("request_sha256") and job["request_sha256"] != sha:
                raise SourceFormatError("Файл изменился после загрузки")
        else:
            report["downloads"] += 1
            sha = await asyncio.to_thread(client.download, item, path)
        prior = None
        if key in old:
            async with self.engine.connect() as conn:
                prior = (
                    (await conn.execute(select(files).where(files.c.id == old[key]["id"])))
                    .mappings()
                    .one()
                )
        if prior and sha == prior["sha256"]:
            for opt in ("bindings", "ended"):
                if opt in prior["item"]:
                    item[opt] = prior["item"][opt]
            if (
                item["stamp"] == prior["item"]["stamp"]
                and prior["path"]
                and self.storage.path(prior["path"]).is_file()
            ):
                return "unchanged", None
            records = prior["records"]
            status = "reissued"
        else:
            report["parses"] += 1
            records = await asyncio.to_thread(_records, path, item, self.settings)
            if prior:
                _check_shape(prior, records)
            status = "accepted"
        item.update(rows=len(records), counts=dict(Counter(r["status"] for r in records)))
        return status, await self.stage(job, source, key, item, path, sha, records)

    async def _series(self, client, job, source, step, old, temp, report):
        key, action = step["key"], step["action"]
        previous = old.get(key)
        if action == "rollback":
            prior, path = await self._restore(source, key, previous)
            records = prior["records"]
            if ("item_display" if key.startswith("xlsx/") else "pdf_section") not in records[0]:
                records = await asyncio.to_thread(_records, path, prior["item"], self.settings)
            return action, await self.stage(
                job, source, key, prior["item"], path, prior["sha256"], records
            )
        if action in {"bind", "end", "unbind"}:
            async with self.engine.connect() as conn:
                records = await conn.scalar(
                    select(files.c.records).where(files.c.id == previous["id"])
                )
            item = _manual(previous["item"], job["parameters"], records)
            return action, {**previous, "item": item}
        if action == "download":
            return await self._download(client, job, source, step, old, temp, report)
        return action, None

    @staticmethod
    def _adjust(previous, step, status):
        if not previous:
            return None
        item = previous["item"]
        if status == "unchanged":
            current = {**item, **step["item"]}
            current.pop("missing_original", None)
            current.pop("suspended", None)
        elif status in ("missing", "review") and step["key"].startswith("promo/"):
            current = {**item, "suspended": True}
        else:
            return None
        if current != item:
            return {**previous, "item": current}
        return None

    async def execute(self, job, source, progress):
        client = AdlClient(self.http, source)
        report = dict(html_requests=0, downloads=0, parses=0, series=[], new_versions=0)
        old = await self._current(source["id"])
        changes = {}
        await progress(job, stage="Сверка публикаций АДЛ")
        steps = await self._steps(client, job, old, report)
        for step in steps:
            key, item = step["key"], step["item"]
            await progress(job, stage="АДЛ · " + item["title"], **report)
            reason = step["reason"]
            try:
                with TemporaryDirectory(dir=self.storage.staging(job["id"]).parent) as tmp:
                    status, change = await self._series(
                        client, job, source, step, old, Path(tmp), report
                    )
                    change = change or self._adjust(old.get(key), step, status)
                    if change:
                        changes[key] = change
            except Conflict:
                raise
            except (SourceAccessError, SourceFormatError, SQLAlchemyError, OSError) as exc:
                status = "error"
                reason = (
                    str(exc)
                    if isinstance(exc, ValueError)
                    else (
                        "Сбой сохранения файла"
                        if isinstance(exc, OSError)
                        else "Ошибка транзакции серии"
                    )
                )
            active = changes.get(key, old.get(key)) or {}
            accepted = active.get("item", {})
            report["series"].append(
                dict(
                    key=key,
                    title=item["title"],
                    stamp=item.get("stamp"),
                    raw_stamp=item.get("raw_stamp"),
                    status=status,
                    reason=reason,
                    accepted_stamp=accepted.get("stamp"),
                    sha256=active.get("sha256"),
                    rows=accepted.get("rows"),
                    filename=item.get("filename"),
                )
            )
        report["incomplete"] = any(r["reason"] for r in report["series"])
        report["message"] = (
            "Частично обновлено"
            if report["incomplete"]
            else "Прайсы АДЛ обновлены"
            if changes
            else "Серия проверена без изменений"
            if job.get("filename") or job["parameters"].get("series")
            else CURRENT
        )
        if not old and not changes:
            await progress(job, stage="Нет принятых серий АДЛ", **report)
            raise SourceFormatError(
                "Не принята ни одна серия АДЛ · " + report["series"][0]["reason"]
            )
        parsed = None
        if changes:
            await progress(job, stage="Сопоставление прайсов и акций АДЛ", **report)
            docs = await self._current(source["id"], records=True)
            for key, change in changes.items():
                docs[key] = {**docs.get(key, {}), **change}
            try:
                rate = await self.rate()
            except (SourceAccessError, SourceFormatError) as error:
                rate = None
                report["rate_error"] = str(error)
            parsed = await asyncio.to_thread(_collect, docs, rate, today())
            if not parsed.rows:
                raise SourceFormatError(
                    "Нет проверенных предложений АДЛ. Действующий каталог сохранён"
                )
            if job["parameters"].get("action") == "bind" and not any(
                p.get("series") == steps[0]["key"]
                and p.get("line_id") == job["parameters"]["line_id"]
                for i in parsed.rows
                if i["source_key"] == job["parameters"]["target"]
                for p in i["raw"]["source_terms"]["promos"]
            ):
                raise SourceFormatError(
                    "Привязка АДЛ не подтверждена. Проверьте единицу и исполнение"
                )
        await progress(job, stage="Завершение проверки АДЛ", **report)
        await self._commit(job, source, old, changes, parsed, report)
        if job.get("filename"):
            self.storage.staging(job["id"]).unlink(missing_ok=True)

    async def _commit(self, job, source, old, changes, parsed, report):
        sid = source["id"]
        async with self.engine.begin() as conn:
            if parsed:
                await catalog_lock(conn)
            await self.store.lock_revision(conn, job, source)
            active = dict(
                (
                    await conn.execute(
                        select(files.c.series, files.c.id).where(
                            files.c.source_id == sid, files.c.is_current
                        )
                    )
                )
                .tuples()
                .all()
            )
            if active != {k: v["id"] for k, v in old.items()}:
                raise Conflict("Во время задания изменились принятые серии АДЛ")
            for key, doc in changes.items():
                if active.get(key) == doc["id"]:
                    await conn.execute(
                        update(files).where(files.c.id == doc["id"]).values(item=doc["item"])
                    )
                    continue
                await conn.execute(
                    update(files).where(files.c.id == active.get(key)).values(is_current=False)
                )
                await conn.execute(
                    update(files)
                    .where(files.c.id == doc["id"])
                    .values(accepted_at=func.clock_timestamp(), is_current=True)
                )
            if parsed:
                await self._publish(conn, job, source, parsed, report, {**old, **changes})
            for info in report["series"]:
                await log(
                    conn,
                    "adl_series",
                    job["actor"],
                    info["status"],
                    job_id=job["id"],
                    source_id=sid,
                    details=info,
                )
            await self.jobs.finish(conn, job, summary=report)
            failure = report["message"] if report["incomplete"] else None
            await conn.execute(
                update(sources)
                .where(sources.c.id == sid)
                .values(
                    connection_ok=not failure,
                    connection_http_status=200
                    if report["html_requests"]
                    else source["connection_http_status"],
                    connection_checked_at=func.clock_timestamp(),
                    connection_error=failure,
                    last_error=failure,
                    last_checked_at=source["last_checked_at"]
                    if failure or not report["html_requests"]
                    else func.clock_timestamp(),
                )
            )
        if changes:
            await self._rotate(sid)

    async def _publish(self, conn, job, source, parsed, report, docs):
        sid = source["id"]
        price_id = uuid4()
        previous = await latest(conn, sid)
        manifest = {k: dict(**d["item"], sha256=d["sha256"]) for k, d in docs.items()}
        content = json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode()
        name = "ADL.json"
        await conn.execute(
            insert(price_lists).values(
                id=price_id,
                source_id=sid,
                job_id=job["id"],
                sha256=fingerprint(manifest),
                filename=name,
                size=len(content),
                source_url=source["url"],
                origin="manual" if job.get("filename") else "website",
                received_at=datetime.now(UTC),
                is_current=False,
                parser_version=VERSION,
                summary={},
            )
        )
        # У предыдущей ручной загрузки иные ключи. До подтверждения привязки
        # отключать такие предложения по отсутствию в новом файле нельзя.
        scope = source
        saved = {}
        if previous:
            scope = {**source, "full_catalog": False}
            saved = await self._carry_forward(conn, previous, price_id, parsed)
            parsed = replace(parsed, rows=[r for r in parsed.rows if r["source_key"] not in saved])
        metrics = await self.store.publisher.publish(
            conn, scope, parsed, price_id, previous["id"] if previous else None
        )
        if previous:
            active = select(observations.c.source_item_key).where(
                observations.c.price_list_id == price_id
            )
            former = select(observations.c.offer_id).where(
                observations.c.price_list_id == previous["id"],
                observations.c.original_payload["adl"].astext == "true",
            )
            disabled = await conn.execute(
                update(offers)
                .where(
                    offers.c.source_id == sid,
                    offers.c.id.in_(former),
                    offers.c.source_item_key.not_in(active),
                    offers.c.is_available_in_source,
                )
                .values(is_available_in_source=False, updated_at=func.now())
            )
            metrics["disabled_items"] = disabled.rowcount
            metrics["supplier_products"] = await conn.scalar(
                select(func.count(func.distinct(offers.c.product_id))).where(
                    offers.c.supplier_id == source["supplier_id"], offers.c.is_available_in_source
                )
            )
            for field in ("unique_codes", "published_codes", "unchanged_items", "unchanged_prices"):
                metrics[field] += len(saved)
        report.update(metrics, price_list_id=str(price_id), filename=name)
        if previous:
            await conn.execute(
                update(price_lists)
                .where(price_lists.c.id == previous["id"])
                .values(is_current=False)
            )
        await conn.execute(
            update(price_lists)
            .where(price_lists.c.id == price_id)
            .values(
                is_current=True,
                summary={**report, "issues": parsed.issues, "manifest": manifest},
                accepted_at=func.clock_timestamp(),
            )
        )

    @staticmethod
    async def _carry_forward(conn, previous, price_id, parsed):
        """Переносим неизменённые наблюдения без перепривязки и перезаписи предложений."""
        old = observations.c
        known = {
            key: (signature, name, model)
            for key, signature, name, model in await conn.execute(
                select(
                    old.source_item_key,
                    old.original_payload["signature"].astext,
                    offers.c.original_name,
                    old.original_payload["_identity"]["model"].astext,
                )
                .join(offers, offers.c.id == old.offer_id)
                .where(old.price_list_id == previous["id"], old.is_primary)
            )
        }
        keep = {
            r["source_key"]
            for r in parsed.rows
            if known.get(r["source_key"])
            == (r["raw"]["signature"], r["values"]["name"], r["values"].get("model"))
        }
        if keep:
            fields = [
                "price_list_id",
                "row_number",
                "source_id",
                "offer_id",
                "offer_version_id",
                "sheet_name",
                "source_item_key",
                "original_payload",
                "is_primary",
                "observed_at",
            ]
            await conn.execute(
                insert(observations).from_select(
                    fields,
                    select(
                        literal(price_id),
                        len(parsed.rows) + func.row_number().over(order_by=old.id),
                        *[old[k] for k in fields[2:]],
                    ).where(
                        old.price_list_id == previous["id"],
                        old.is_primary,
                        old.source_item_key.in_(keep),
                    ),
                )
            )
        return keep

    async def _rotate(self, sid):
        """Две разные принятые контрольные суммы каждой серии, независимо от переизданий."""
        async with self.engine.begin() as conn:
            await self.jobs.lock_source(conn, sid)
            rows = (
                await conn.execute(
                    select(
                        files.c.id,
                        files.c.series,
                        files.c.path,
                        files.c.sha256,
                        files.c.accepted_at,
                    )
                    .where(files.c.source_id == sid, files.c.path.is_not(None))
                    .order_by(files.c.accepted_at.desc().nullslast())
                )
            ).all()
            paths = set()
            stale = set()
            retained = {}
            for row in rows:
                hashes = retained.setdefault(row.series, set())
                if row.accepted_at and (len(hashes) < 2 or row.sha256 in hashes):
                    hashes.add(row.sha256)
                    paths.add(row.path)
                else:
                    stale.add(row.path)
            for path in stale - paths:
                await conn.execute(
                    update(files)
                    .where(files.c.source_id == sid, files.c.path == path)
                    .values(path=None, records=None)
                )
                self.storage.path(path).unlink(missing_ok=True)
