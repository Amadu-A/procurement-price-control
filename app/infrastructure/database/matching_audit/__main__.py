# app/infrastructure/database/matching_audit/__main__.py
"""Однократная проверка текущего каталога. Никаких заданий, исправлений или обращений к моделям."""

import asyncio
import json
import os
import sys
import time
from contextlib import ExitStack, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path

from app.infrastructure.database.connection import database
from app.infrastructure.database.matching_audit.data import (
    details,
    prior,
    reading,
    revision,
    scan,
    unchanged,
)
from app.infrastructure.database.matching_audit.groups import Output, analyse
from app.infrastructure.database.matching_audit.impact import impact
from app.infrastructure.database.matching_audit.report import report
from app.settings import Settings


def utc():
    return datetime.now(UTC).isoformat()


def save(folder: Path, stats: dict):
    risk = stats["risk"]
    with ExitStack() as stack:
        out = Output(
            stack, folder / "impact.csv", "scenario unit count uncertainty risk control".split()
        )
        for scenario, unit, n, caution, danger, check in [
            (
                "Разделение",
                "добавленные карточки",
                risk["split_delta"],
                "верхняя оценка",
                "смена UUID у части строк",
                "проверка исходных единиц",
            ),
            (
                "Объединение",
                "изменение числа карточек",
                risk["merge_delta"],
                "только полные однородные группы",
                "защищённые ссылки",
                "проверка всех источников",
            ),
            (
                "Общие товары",
                "изменение числа общих карточек",
                risk["delta_multi"],
                "совместный сценарий",
                "ошибка отбора",
                "пересчёт по юрлицам",
            ),
            (
                "Предложения",
                "изменение числа записей",
                0,
                "при сохранении ID",
                "потеря истории при удалении",
                "контроль ссылок версий",
            ),
            (
                "Сопоставимые минимумы",
                "компоненты с изменением",
                risk["price_changed"],
                "только однородные условия",
                "несопоставимые тарифы",
                "сравнение множеств минимумов",
            ),
            (
                "Характеристики и Qdrant",
                "исходные UUID",
                risk["conflict_cards"] + risk["merge_cards"],
                "понадобится проверка новых UUID",
                "устаревшие точки",
                "переиндексировать после решения",
            ),
            (
                "1С",
                "активные ссылки",
                stats["impact"]["onec"]["union"]["links"],
                "неизвестны внешние потребители",
                "сохранить UUID и историю",
                "проверка карты переноса",
            ),
        ]:
            out.add(
                dict(
                    scenario=scenario,
                    unit=unit,
                    count=n,
                    uncertainty=caution,
                    risk=danger,
                    control=check,
                )
            )
        for n, r in stats["impact"]["specifications"].items():
            out.add(
                dict(
                    scenario="Спецификация " + n,
                    unit="выбранные строки под риском",
                    count=r.get("selected_at_risk"),
                    uncertainty=r["status"],
                    risk=r.get("amount_at_risk"),
                    control="фиксированные цены снимка",
                )
            )
    (folder / "REPORT.md").write_text(report(stats), encoding="utf-8")
    (folder / "summary.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )


async def run(engine, folder: Path, sha: str):
    started = time.monotonic()
    stats = dict(start=utc(), sha=sha)
    blocks, needed, repeated, controls = await scan(engine, stats)
    data = await details(engine, needed, stats)
    history = await prior(engine, repeated, stats)
    splits, merges = analyse(folder, stats, data, blocks, history, controls)
    async with reading(engine) as conn:
        stats["impact"] = await impact(conn, splits, merges)
        stats["after"] = await revision(conn)
    if not unchanged(stats["before"], stats["after"]):
        raise RuntimeError(
            "Ревизия изменилась во время аудита. Повторите после завершения публикации."
        )
    stats.update(end=utc(), seconds=round(time.monotonic() - started, 2))
    save(folder, stats)
    return stats


async def main():
    os.umask(0o077)
    folder = Path(".tmp/reports/product-matching-audit")
    folder.mkdir(parents=True, mode=0o700, exist_ok=False)
    engine = database(Settings())
    try:
        stats = await run(engine, folder, os.environ["AUDIT_SHA"])
        print("Проверено", stats["active"], stats["seconds"], "с", flush=True)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    with redirect_stdout(sys.stderr):
        asyncio.run(main())
