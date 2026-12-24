# app/application/santech_repeat.py
"""Адресное извлечение после допуска. Результаты отделены от их применения в рабочей БД."""

import asyncio
import json
import os
from collections import Counter, defaultdict
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic
from typing import Protocol
from uuid import UUID

from app.application.specification_name_matching import SearchUnavailable
from app.application.timing import timed
from app.domain.catalog_characteristics_extractor import valid_proposal as valid_shape
from app.domain.catalog_enrichment import input_hash, read_answer
from app.domain.characteristics import dictionary
from app.domain.santech_facts import SUPPLIER_PROMPT_VERSION, SUPPLIER_VALIDATION_VERSION, reconcile
from app.domain.santech_response import supplier_row

ATTEMPTS = 3


class RepeatStore(Protocol):
    """Источник страниц действующих предложений и сигнал приоритета рабочей очереди."""

    def pages(self) -> AsyncIterator[list[dict]]: ...
    async def busy(self) -> bool: ...


class CatalogModel(Protocol):
    """Тот же пакетный вызов, что у обычного обогащения каталога."""

    async def extract_catalog(self, rows: list[dict]) -> dict: ...


class RepeatSettings(Protocol):
    """Существующие ограничения сервиса на частоту и длительность обращения к модели."""

    spec_vlm_model: str
    catalog_vlm_timeout: int
    catalog_vlm_interval: int


def _write(path: Path, data: dict) -> None:
    """Сбой записи не повреждает уже сохранённые результаты этого предложения."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    stream = NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump(data, stream, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _identity(item: dict) -> dict:
    """Связь с карточкой может измениться, доказательством остаётся само предложение."""
    return dict(
        hash=item["hash"],
        offer_id=str(item["offer_id"]),
        source_id=str(item["source_id"]),
        supplier_id=str(item["supplier_id"]),
        dictionary_version=dictionary().version,
        dictionary_revision=dictionary().revision,
        prompt_version=SUPPLIER_PROMPT_VERSION,
        validation_version=SUPPLIER_VALIDATION_VERSION,
    )


def _path(report_dir: Path, item: dict, revision: str) -> Path:
    """Ключ включает отбор поставщика, версию логики, данные и идентификатор предложения."""
    oid = UUID(str(item["offer_id"])).hex
    signature = input_hash(
        dict(_identity(item), revision=revision, fields=item["fields"], guard=item.get("guard"))
    )
    return report_dir / "extractions" / oid[:2] / f"{oid}-{signature}.json"


def read_result(report_dir: Path, item: dict, revision: str) -> dict | None:
    """Возвращает только целый результат для того же поставщика, входа и ревизии."""
    try:
        document = json.loads(_path(report_dir, item, revision).read_text(encoding="utf-8"))
    except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(document, dict) or document.get("revision") != revision:
        return None
    result = document.get("result")
    if (
        not isinstance(result, dict)
        or result.get("incomplete") is not False
        or not isinstance(result.get("facts"), list)
        or not isinstance(result.get("issues"), list)
        or any(result.get(k) != v for k, v in _identity(item).items())
        or input_hash(result.get("input")) != input_hash(item["fields"])
        or document.get("checksum") != input_hash(result)
        or input_hash(item.get("previous"))
        not in (document.get("before"), document.get("checksum"))
    ):
        return None
    return result


def _proposals(entries: list[dict]) -> tuple[list | None, str]:
    """Не переносит значения между строками и не выдаёт повреждённый ответ за пустой."""
    if len(entries) != 1:
        return None, "duplicate" if entries else "missing"
    values = entries[0].get("characteristics")
    if (
        set(entries[0]) != {"row_id", "characteristics"}
        or not isinstance(values, list)
        or len(values) > 80
        or (values and not any(valid_shape(v) for v in values))
    ):
        return None, "structure"
    return values, ""


class Run:
    """Держит в памяти счётчики и текущий пакет. Каждый успех сразу переживает перезапуск."""

    def __init__(
        self,
        store: RepeatStore,
        models: CatalogModel,
        settings: RepeatSettings,
        report_dir: Path,
        batch: int,
        revision: str,
    ) -> None:
        self.store, self.models, self.settings = store, models, settings
        self.directory, self.revision, self.batch = report_dir, revision, batch
        self.started = monotonic()
        self.metrics = Counter(
            seen=0,
            written=0,
            reused=0,
            empty=0,
            requests=0,
            sent=0,
            retries=0,
            prompt_tokens=0,
            completion_tokens=0,
            busy_waits=0,
        )
        self.reasons = Counter()
        self.failed: dict[str, str] = {}

    def progress(self, status: str) -> dict:
        """Для текущего прохода показывает отдельно новые, повторно использованные и пропуски."""
        complete = self.metrics["written"] + self.metrics["reused"]
        report = dict(
            self.metrics,
            status=status,
            revision=self.revision,
            batch=self.batch,
            model=self.settings.spec_vlm_model,
            complete=complete,
            failed=len(self.failed),
            reasons=dict(self.reasons),
            seconds=round(monotonic() - self.started, 3),
            updated_at=datetime.now(UTC).isoformat(),
        )
        _write(self.directory / "repeat_progress.json", report)
        return report

    async def request(self, rows: list[dict]) -> tuple[dict, str]:
        """Один запрос за раз, с интервалом и проверкой очереди перед каждой отправкой."""
        if self.metrics["requests"]:
            await asyncio.sleep(self.settings.catalog_vlm_interval)
        while await self.store.busy():
            self.metrics["busy_waits"] += 1
            self.progress("waiting")
            await asyncio.sleep(self.settings.catalog_vlm_interval)
        self.metrics.update(requests=1, sent=len(rows))
        try:
            async with asyncio.timeout(self.settings.catalog_vlm_timeout):
                reply = await self.models.extract_catalog(rows)
        except (SearchUnavailable, TimeoutError):
            return {}, "unavailable"
        usage = reply["usage"]
        for field in ("prompt_tokens", "completion_tokens"):
            self.metrics[field] += usage.get(field, 0)
        if reply["finish"] == "length":
            self.metrics["truncated"] += 1
        elif reply["finish"] != "stop":
            return {}, "finish"
        by_row = defaultdict(list)
        for entry in read_answer(reply["content"]):
            idx = entry.get("row_id") if isinstance(entry, dict) else None
            if type(idx) is int and 0 <= idx < len(rows):
                by_row[idx].append(entry)
            else:
                self.metrics["foreign_rows"] += 1
        return by_row, ""

    def save(self, item: dict, row: dict, proposals: list) -> None:
        """Записывает результат в формате characteristic_extraction без полного ответа модели."""
        facts, issues = reconcile(row, proposals, item)
        result = dict(
            _identity(item),
            model=self.settings.spec_vlm_model,
            extracted_at=datetime.now(UTC).isoformat(),
            facts=facts,
            issues=issues,
            input=item["fields"],
            incomplete=False,
        )
        document = dict(
            revision=self.revision,
            result=result,
            checksum=input_hash(result),
            before=input_hash(item.get("previous")),
        )
        _write(_path(self.directory, item, self.revision), document)
        self.metrics.update(written=1, empty=int(not facts))

    async def process(self, items: list[dict], first_attempt: int = 0) -> bool:
        """Повторяет только незавершённые строки. При отказе целого пакета останавливает проход."""
        pending = items
        for attempt in range(first_attempt, ATTEMPTS):
            if attempt:
                self.metrics["retries"] += len(pending)
            rows = [supplier_row(idx, item["fields"]) for idx, item in enumerate(pending)]
            by_row, failure = await self.request(rows)
            retry = []
            for idx, item in enumerate(pending):
                values, reason = _proposals(by_row.get(idx, []))
                if values is None:
                    self.reasons[failure or reason] += 1
                    retry.append(item)
                    if attempt + 1 == ATTEMPTS:
                        self.failed[str(item["offer_id"])] = failure or reason
                else:
                    self.save(item, rows[idx], values)
            self.progress("running")
            pending = retry
            if not pending:
                return True
            if len(pending) > 1 and attempt + 1 < ATTEMPTS and not failure:
                step = max(1, len(items) // 2)
                if step < len(pending):
                    ok = False
                    for start in range(0, len(pending), step):
                        ok = await self.process(pending[start : start + step], attempt + 1) or ok
                    return ok
        return len(pending) < len(items)

    async def process_pages(self) -> dict:
        """Повторная сверка перечитывает актуальный набор предложений, включая новые и изменённые."""
        seen = set()
        waiting = []
        async for page in self.store.pages():
            for item in page:
                oid = str(item["offer_id"])
                if oid in seen:
                    raise ValueError("Повтор offer_id в выборке предложений")
                if item["fields"]["catalog_name"] != item["fields"]["name"]:
                    raise ValueError("Ожидалось собственное имя предложения")
                seen.add(oid)
                self.metrics["seen"] += 1
                existing = read_result(self.directory, item, self.revision)
                if existing and existing["model"] == self.settings.spec_vlm_model:
                    self.metrics.update(reused=1, empty=int(not existing["facts"]))
                    continue
                waiting.append(item)
                if len(waiting) == self.batch:
                    if not await self.process(waiting):
                        return self.progress("stalled")
                    waiting = []
            self.progress("running")
        if waiting and not await self.process(waiting):
            return self.progress("stalled")
        return self.progress("failed" if self.failed else "complete")


@timed
async def repeat(
    store: RepeatStore,
    models: CatalogModel,
    settings: RepeatSettings,
    report_dir: Path,
    batch: int,
    revision: str,
) -> dict:
    """После внешней проверки допуска готовит результаты на диске без записи в базу."""
    if not revision or type(batch) is not int or not 1 <= batch <= 100:
        raise ValueError("Не задана ревизия или неверный размер пакета")
    report_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    report_dir.chmod(0o700)
    (report_dir / "extractions").mkdir(mode=0o700, exist_ok=True)
    run = Run(store, models, settings, report_dir, batch, revision)
    run.progress("running")
    try:
        return await run.process_pages()
    except (Exception, asyncio.CancelledError):
        run.progress("interrupted")
        raise
    finally:
        _write(report_dir / "repeat_errors.json", {"revision": revision, "errors": run.failed})
