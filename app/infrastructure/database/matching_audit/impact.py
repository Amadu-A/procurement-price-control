# app/infrastructure/database/matching_audit/impact.py
"""Пересечение известных карточек с контрольными расчётами и связями 1С. Только чтение."""

import asyncio
import json
import os
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.infrastructure.database.active_offers import active_offer, offer_tables
from app.infrastructure.database.schema import offers

_CONTROLS = {
    75: ["spec_test_2.xlsx"],
    87: ["test_specification.xlsx"],
    32: ["specification.xlsx", "specification _8_.xlsx"],
}
_JOBS = text("""
    SELECT id, finished_at, progress->>'result_path' AS folder,
           progress->>'currency' AS currency, progress->>'budget_total' AS budget_total,
           progress->>'priced' AS priced, parameters->>'budget' AS budget,
           parameters->>'web' AS web
    FROM processing_jobs
    WHERE kind='spec_pricing' AND status='succeeded' AND finished_at IS NOT NULL
      AND filename = ANY(CAST(:files AS text[])) AND progress->>'total'=:size
      AND parameters->>'expired' IS DISTINCT FROM 'true'
      AND parameters->>'names' IS DISTINCT FROM 'false'
      AND parameters->>'articles' IS DISTINCT FROM 'false'
    ORDER BY (parameters->>'web' IS DISTINCT FROM 'true') DESC, finished_at DESC NULLS LAST, id
    LIMIT 12
""")
_LINKS = text("""
    WITH refs AS (
        SELECT product_id, count(*) FILTER (WHERE revoked_at IS NULL) AS links,
               count(*) FILTER (WHERE revoked_at IS NOT NULL) AS revoked
        FROM product_mappings WHERE product_id=ANY(CAST(:ids AS uuid[]))
        GROUP BY product_id
    ), uses AS (
        SELECT c.product_id, count(DISTINCT c.id) AS candidates, count(i.id) AS order_lines
        FROM procurement_candidates c
        LEFT JOIN procurement_allocations a ON a.candidate_id=c.id
        LEFT JOIN order_plan_items i ON i.allocation_id=a.id
        WHERE c.product_id=ANY(CAST(:ids AS uuid[])) GROUP BY c.product_id
    )
    SELECT product_id, coalesce(links,0) AS links, coalesce(revoked,0) AS revoked,
           coalesce(candidates,0) AS candidates, coalesce(order_lines,0) AS order_lines
    FROM refs FULL JOIN uses USING (product_id)
""")


def _read(root: Path, job: dict, size: int) -> tuple[list[dict], str]:
    """Снимок worker до ручных решений и веб-дополнений, не требующий пересборки."""
    directory = root / str(UUID(str(job["id"]))) / str(UUID(str(job["folder"])))
    path = directory / "choices.json"
    if not path.exists():
        path = directory / "result.json"
    if not path.resolve(strict=True).is_relative_to(root.resolve(strict=True)):
        raise ValueError("Файл вне хранилища спецификаций")
    if path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("Снимок превышает предел диагностического чтения")
    data = json.loads(path.read_text(encoding="utf-8-sig"), parse_float=Decimal)
    if path.name == "result.json":
        rows = []
        for item in data["items"]:
            price = item["pricing"]
            rows.append(
                dict(
                    automatic=price.get("automatic_pricing") or price,
                    choices=price.get("variants", []),
                )
            )
    else:
        rows = data
    if not isinstance(rows, list) or len(rows) != size:
        raise ValueError("Не совпало число строк")
    return rows, path.name


def _amount(raw: str | None) -> Decimal:
    value = Decimal(str(raw))
    if not value.is_finite() or value < 0:
        raise ValueError("Недопустимая сумма партии")
    return value


def _compare(
    rows: list[dict], job: dict, splits: set[str], merges: set[str], current: dict[str, str]
) -> dict:
    """Границы потери покрытия, если исключить все выбранные спорные позиции без замены."""
    risk = splits | merges
    selected = alternatives = split_rows = merge_rows = both = 0
    priced = priced_at_risk = inactive = references = missing_id = 0
    amount = exposure = Decimal(0)
    for row in rows:
        quote = row["automatic"]
        oid = quote.get("offer_id")
        used = {quote.get("product_id"), current.get(oid)} - {None}
        choices = {
            pid
            for choice in row["choices"]
            for pid in (choice.get("product_id"), current.get(choice.get("offer_id")))
            if pid
        }
        touched = used | choices
        split_rows += bool(touched & splits)
        merge_rows += bool(touched & merges)
        both += bool(touched & splits and touched & merges)
        affected = bool(used & risk)
        selected += affected
        alternatives += bool(not affected and choices & risk)
        if quote.get("total") is None:
            continue
        if quote.get("currency") != job["currency"] or quote.get("source_type") == "web":
            raise ValueError("Нет сопоставимой суммы локального расчёта")
        value = _amount(quote["total"])
        amount += value
        priced += 1
        missing_id += not used
        inactive += bool(oid and oid not in current)
        references += quote.get("status") == "reference"
        if affected:
            priced_at_risk += 1
            exposure += value
    if priced != int(job["priced"]) or amount != _amount(job["budget_total"]):
        raise ValueError("Сумма или число строк не совпадают со снимком задания")
    return dict(
        status="measured",
        priced=priced,
        currency=job["currency"],
        budget_total=str(amount),
        references=references,
        inactive_selected=inactive,
        priced_without_product=missing_id,
        split_rows=split_rows,
        merge_rows=merge_rows,
        both_rows=both,
        rows_at_risk=selected + alternatives,
        selected_at_risk=selected,
        alternatives_only=alternatives,
        priced_at_risk=priced_at_risk,
        amount_at_risk=str(exposure),
        budget_if_excluded=str(amount - exposure),
        priced_if_excluded=priced - priced_at_risk,
    )


async def _control(conn: AsyncConnection, size: int, splits: set[str], merges: set[str]) -> dict:
    jobs = (await conn.execute(_JOBS, dict(size=str(size), files=_CONTROLS[size]))).mappings().all()
    skipped = 0
    for job in jobs:
        try:
            rows, source = await asyncio.to_thread(
                _read, Path(os.environ["DATA_DIR"]) / "specifications", job, size
            )
            ids = {
                UUID(str(price["offer_id"]))
                for row in rows
                for price in (row["automatic"], *row["choices"])
                if price.get("offer_id")
            }
            stmt = (
                select(offers.c.id, offers.c.product_id)
                .select_from(offer_tables())
                .where(active_offer(), offers.c.id.in_(ids))
            )
            current = {str(oid): str(pid) for oid, pid in await conn.execute(stmt)}
            result = _compare(rows, job, splits, merges, current)
        except (OSError, KeyError, TypeError, ValueError, InvalidOperation, AttributeError):
            # Ротация файлов допускается между чтением строки БД и открытием снимка.
            skipped += 1
            continue
        return dict(
            result,
            finished_at=job["finished_at"].isoformat(),
            source=source,
            budget=job["budget"] == "true",
            web=job["web"] == "true",
            skipped=skipped,
        )
    return dict(
        status="no_valid_snapshot" if jobs else "no_saved_job",
        skipped=skipped,
        selected_at_risk=None,
        amount_at_risk=None,
        budget_if_excluded=None,
    )


async def impact(conn: AsyncConnection, splits: set[str], merges: set[str]) -> dict:
    """Агрегаты для отчёта. Не выгружаем GUID, реквизиты, имена и содержимое документов."""
    groups = dict(splits=splits, merges=merges, union=splits | merges)
    refs = (
        (await conn.execute(_LINKS, dict(ids=[UUID(i) for i in groups["union"]]))).mappings().all()
    )
    onec = {}
    for label, cards in groups.items():
        matching = [r for r in refs if str(r["product_id"]) in cards]
        onec[label] = dict(
            products=sum(r["links"] > 0 for r in matching),
            **{
                k: sum(r[k] for r in matching)
                for k in ("links", "revoked", "candidates", "order_lines")
            },
        )
    return dict(
        onec=onec,
        specifications={str(n): await _control(conn, n, splits, merges) for n in _CONTROLS},
        method=(
            "До 12 последних расчётов на каждую длину контрольной книги с включённым поиском "
            "по артикулам и названиям. Выбран первый проверенный автоматический снимок "
            "с приоритетом заданий без веб-поиска. Сверены суммы партий и число цен. "
            "Проверяется ID карточки в снимке и у действующего предложения сейчас. "
            "Учитываются варианты для ручного выбора, каждый ряд один раз. "
            "Суммы относятся к бюджету закупки. Потеря покрытия от 0 до amount_at_risk, "
            "если исключить все затронутые выбранные строки без замены. "
            "Новый подбор и изменение скидок не моделируются. "
            "В 1С products означает число карточек с действующими связями."
        ),
    )
