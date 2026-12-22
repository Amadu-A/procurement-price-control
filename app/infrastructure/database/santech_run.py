# app/infrastructure/database/santech_run.py
"""Закрытая операторская команда разового прохода. При запуске сервиса не вызывается."""

import argparse
import asyncio
import hashlib
import json
import os
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.application.santech_repeat import Run, read_result
from app.domain.catalog import fingerprint
from app.domain.catalog_enrichment import input_hash
from app.domain.characteristics import Dictionary, dictionary, install
from app.infrastructure.database.characteristics import refresh_products, skip_retag
from app.infrastructure.database.connection import database
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.santech_repeat import Store, check_stamps, publish_page, undo_page
from app.infrastructure.database.term_registry import snapshot, state
from app.infrastructure.specification_search import SharedModels
from app.settings import Settings


def code_hash() -> str:
    """Привязка допуска к полному исполняемому дереву Python, включая логику сохранения."""
    root = Path(__file__).resolve().parents[3]
    checksum = hashlib.sha256()
    for path in sorted((root / "app").rglob("*.py"), key=lambda p: p.as_posix()):
        stamp = hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        checksum.update(f"{stamp}  {path.relative_to(root).as_posix()}\n".encode())
    return checksum.hexdigest()


def config(settings: Settings) -> dict:
    return {
        k: getattr(settings, k)
        for k in (
            "spec_vlm_model",
            "catalog_vlm_batch",
            "catalog_vlm_timeout",
            "catalog_vlm_interval",
            "catalog_vlm_max_tokens",
        )
    }


def admission(folder: Path, settings: Settings) -> str:
    gate = json.loads((folder / "quality_gate.json").read_text(encoding="utf-8"))
    digest = code_hash()
    if (
        gate.get("status") != "PASS"
        or gate.get("code") != digest
        or gate.get("settings") != config(settings)
        or gate.get("dictionary") != [dictionary().version, dictionary().revision]
        or gate.get("rows", 0) < 300
        or not gate.get("checks")
        or not all(v is True for v in gate["checks"].values())
    ):
        raise Conflict("Нет допуска для действующей сборки, словаря и параметров")
    for filename in ("final-gold.json", "final300.json"):
        if hashlib.sha256((folder / filename).read_bytes()).hexdigest() != gate["hashes"][filename]:
            raise Conflict("Изменился контрольный набор")
    return digest


def journal(folder: Path, event: str, **details) -> None:
    with (folder / "journal.jsonl").open("a", encoding="utf-8") as log:
        entry = dict(time=datetime.now(UTC).isoformat(), event=event, **details)
        log.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        log.flush()
        os.fsync(log.fileno())


class Publication:
    """Короткая транзакция на проверенный пакет. Вывод модели проходит без блокировок каталога."""

    def __init__(self, db: AsyncEngine, folder: Path, settings: Settings, revision: str) -> None:
        self.db, self.folder = db, folder
        self.batch = min(100, settings.catalog_vlm_batch)
        self.store = Store(db, self.batch)
        self.run = Run(self.store, SharedModels(settings), settings, folder, self.batch, revision)

    async def apply(self, page: list[dict], verify: bool) -> int:
        results = {}
        pending = []
        for item in page:
            if not item["observation_id"] or not item["fields"]["name"]:
                raise Conflict(f"Нет принятого источника {item['offer_id']}")
            result = read_result(self.folder, item, self.run.revision)
            if result and result["model"] == self.run.settings.spec_vlm_model:
                results[item["offer_id"]] = result
            elif verify:
                raise Conflict(f"Новый или изменённый вход {item['offer_id']}")
            else:
                pending.append(item)
        self.run.metrics.update(seen=len(page), reused=len(results))
        if pending:
            await self.run.process(pending)
            for item in pending:
                result = read_result(self.folder, item, self.run.revision)
                if result is None:
                    journal(self.folder, "missing", errors=self.run.failed)
                    raise Conflict(f"Нет подтверждённого ответа {item['offer_id']}")
                results[item["offer_id"]] = result
        if verify and any(
            fingerprint(i["previous"]) != fingerprint(results[i["offer_id"]]) for i in page
        ):
            raise Conflict("После публикации результат изменился")
        digest = input_hash([(str(k), v) for k, v in sorted(results.items())])
        plan = self.folder / "undo" / (digest + ".json")
        async with self.db.begin() as conn:
            await conn.execute(text("SET LOCAL lock_timeout='15s'"))
            if (await state(conn))["revision"] != dictionary().revision:
                raise Conflict("Словарь изменён во время прохода")
            targets = await publish_page(conn, page, results, plan)
            if targets:
                if verify:
                    raise Conflict("При сверке возникли изменения")
                with skip_retag():
                    await refresh_products(conn, targets)
                stored = dict(
                    (
                        await conn.execute(
                            text(
                                "SELECT id,characteristic_extraction FROM supplier_offers WHERE id=ANY(CAST(:ids AS uuid[]))"
                            ),
                            dict(ids=list(results)),
                        )
                    ).all()
                )
                if stored != results:
                    raise Conflict("Записанные поля не совпали с результатом")
        self.run.metrics.update(published_cards=len(targets))
        journal(
            self.folder,
            "verify" if verify else "page",
            digest=digest,
            offers=list(results),
            new=len(pending),
            cards=len(targets),
            metrics=dict(self.run.metrics),
        )
        self.run.progress("verifying" if verify else "running")
        return len(targets)

    async def sweep(self, mode: str) -> dict:
        verify = mode == "verify"
        counts = Counter()
        stamps = {}
        async for page in self.store.pages():
            if (self.folder / "pause").exists():
                self.run.progress("paused")
                raise Conflict("Проход приостановлен по границе пакета")
            counts["changes"] += await self.apply(page, verify)
            counts["offers"] += len(page)
            for item in page:
                oid = item["offer_id"]
                if oid in stamps:
                    raise Conflict("Повтор предложения")
                stamps[oid] = item["stamp"]
            if mode == "first":
                break
        if not stamps:
            raise Conflict("Область обработки пуста")
        if verify:
            async with self.db.begin() as conn:
                await catalog_lock(conn)
                await check_stamps(conn, stamps)
        return dict(counts)

    async def execute(self, mode: str) -> None:
        journal(self.folder, "start", mode=mode, revision=self.run.revision)
        for attempt in range(3):
            try:
                counts = await self.sweep(mode)
                if mode == "all":
                    journal(self.folder, "sweep", **counts)
                    counts = await self.sweep("verify")
            except Conflict as exc:
                journal(self.folder, "conflict", reason=str(exc), attempt=attempt)
                if (
                    mode != "all"
                    or attempt == 2
                    or self.run.failed
                    or (self.folder / "pause").exists()
                ):
                    raise
                await asyncio.sleep(self.run.settings.catalog_vlm_interval)
            else:
                report = self.run.progress("first" if mode == "first" else "complete")
                journal(self.folder, "done", mode=mode, report=report, **counts)
                print(json.dumps(dict(**counts, report=report), ensure_ascii=False), flush=True)
                return


async def operate(mode: str, folder: Path, plan: str | None) -> None:
    settings = Settings()
    db = database(settings)
    try:
        async with db.connect() as control:
            # Весь сеанс защищает только операторскую команду от второго запуска.
            if not await control.scalar(
                text("SELECT pg_try_advisory_lock(hashtextextended('santech:repeat',0))")
            ):
                raise Conflict("Уже идёт повтор Сантехкомплекта")
            install(Dictionary.from_snapshot(await snapshot(control)))
            await control.commit()
            if mode == "undo":
                if not plan or len(plan) != 64 or any(ch not in "0123456789abcdef" for ch in plan):
                    raise Conflict("Укажите контрольную сумму пакета из журнала")
                async with db.begin() as conn:
                    targets = await undo_page(conn, folder / "undo" / (plan + ".json"))
                    with skip_retag():
                        await refresh_products(conn, targets)
                journal(folder, "undo", plan=plan, cards=len(targets))
                print(len(targets))
                return
            revision = admission(folder, settings)
            await Publication(db, folder, settings, revision).execute(mode)
    finally:
        await db.dispose()


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("first", "all", "verify", "undo"))
    parser.add_argument("folder", type=Path)
    parser.add_argument("--plan")
    args = parser.parse_args()
    asyncio.run(operate(args.mode, args.folder, args.plan))


if __name__ == "__main__":
    main()
