# app/infrastructure/database/source_conflicts.py
"""Выбор основной записи внутри книги и закрытие ожиданий старых публикаций."""

import asyncio
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from itertools import batched

from sqlalchemy import func, select, update

from app.application.source_ports import SourceFormatError
from app.domain.catalog import fingerprint
from app.domain.product_identity import known
from app.infrastructure.database.jobs import log
from app.infrastructure.database.schema import jobs, price_lists
from app.infrastructure.database.schema import source_conflicts as reviews


def item_key(row: dict) -> str:
    return row.get("source_key") or row["values"]["ens_number"]


@dataclass
class SourceRows:
    """Повторяемый проход по книге, в том числе по дисковому XML. Исходник не меняем."""

    rows: Iterable[dict]
    selected: dict[str, int]
    xml: bool

    def __iter__(self) -> Iterator[dict]:
        for i, row in enumerate(self.rows):
            if self.selected and (pos := self.selected.get(item_key(row))) is not None:
                row = dict(row, primary=i == pos)
            if self.xml and str(row["raw"].get("available")).lower() in {"false", "0"}:
                row = dict(row, values=dict(row["values"], is_available_in_source=False))
            yield row


def choose_rows(rows: Iterable[dict], check: set[str]) -> dict[str, int]:
    """Профиль уже выделил исполнения и тарифы. Разрешаем только взаимоисключающие строки."""
    choices = defaultdict(list)
    for i, row in enumerate(rows):
        if (key := item_key(row)) in check:
            choices[key].append((i, row))
    selected = {}
    for key, group in choices.items():
        valid = [
            (i, r)
            for i, r in group
            if r["values"].get("name")
            and "invalid" not in r["values"].get("price_flags", {}).values()
        ]
        if not valid:
            valid = [(i, r) for i, r in group if r["primary"]]
        if not valid:
            raise SourceFormatError("Нет основной записи у повторного кода")
        if (
            len({fingerprint(r["raw"]) for _, r in group}) > 1
            or any(r.get("duplicate_conflict") for _, r in group)
            or sum(r["primary"] for _, r in group) > 1
        ):
            selected[key] = valid[-1][0]
    return selected


def incoming_row(source, key, row):
    values = row["values"]
    if source.get("adapter") == "ldrf":
        values = dict(
            values,
            ldrf=True,
            param=row["raw"].get("param"),
            ldrf_ambiguous_sku=row["raw"].get("ldrf_ambiguous_sku"),
        )
    if source.get("adapter") == "adl" and row["raw"].get("adl"):
        # Полное название предназначено для выдачи, диапазон блока не описывает исполнение.
        values = dict(values, name=row["raw"]["name"])
    if detail := row.get("source_details"):
        values = dict(values, name=detail["name"])
    facts = known(
        dict(values, param=row["raw"].get("param"))
        if source.get("adapter") in {"cnp", "ridan", "metallservis"}
        or "ТЭР" in values["name"].upper()
        else values
    )
    context = {} if values.get("brand") else {"missing_order_brand": True}
    if source.get("adapter") in {"cnp", "ridan", "metallservis"}:
        # Не дублируем параметры в _identity. Они уже сохраняются в исходной строке.
        context["param"] = row["raw"].get("param")
    if values["name"] != row["values"]["name"]:
        context["source_display" if row.get("source_details") else "adl_display"] = row["values"][
            "name"
        ]
    return ((source["id"], key), facts, context)


def read_incoming(source: dict, rows: Iterable[dict], historical: dict) -> tuple[list, SourceRows]:
    """Сохраняет в памяти только факты сопоставления и номера спорных строк внутри книги."""
    incoming, check, primary = [], set(), set()
    for row in rows:
        key = item_key(row)
        if key in historical:
            continue
        if (
            row.get("duplicate_conflict")
            or row.get("check_duplicate")
            or (row["primary"] and key in primary)
        ):
            check.add(key)
        if row["primary"]:
            primary.add(key)
            incoming.append(incoming_row(source, key, row))
    del primary
    selected = choose_rows(rows, check) if check else {}
    resolved = SourceRows(rows, selected, source.get("kind") == "openapi")
    if selected:
        incoming = [r for r in incoming if r[0][1] not in selected]
        incoming.extend(
            incoming_row(source, item_key(row), row)
            for row in resolved
            if row["primary"] and item_key(row) in selected
        )
    return incoming, resolved


async def prepare(conn, source, rows, historical, price_id):
    incoming, resolved = await asyncio.to_thread(read_incoming, source, rows, historical)
    for batch in batched(resolved.selected.items(), 500):
        await log(
            conn,
            "source_duplicate",
            "import",
            "succeeded",
            source_id=source["id"],
            details={"price_list_id": str(price_id), "last_valid": {k: i + 1 for k, i in batch}},
        )
    return incoming, resolved


async def sync_counts(conn, price_id):
    """Сохраняет число расхождений на дату приёмки отдельно от текущего остатка."""
    price = (
        (
            await conn.execute(
                select(price_lists).where(price_lists.c.id == price_id).with_for_update()
            )
        )
        .mappings()
        .one()
    )
    counts = dict(
        (
            await conn.execute(
                select(reviews.c.decision, func.count())
                .where(reviews.c.price_list_id == price_id)
                .group_by(reviews.c.decision)
            )
        ).all()
    )
    summary = dict(price["summary"])
    summary.update(
        pending_conflicts=counts.get(None, 0),
        auto_applied=counts.get("applied", 0),
        superseded_codes=counts.get("expired", 0) + counts.get("superseded", 0),
    )
    summary["published_codes"] = (
        summary.get("unique_codes", 0) - summary["pending_conflicts"] - summary["superseded_codes"]
    )
    await conn.execute(
        update(price_lists).where(price_lists.c.id == price_id).values(summary=summary)
    )
    await conn.execute(update(jobs).where(jobs.c.id == price["job_id"]).values(progress=summary))


async def supersede(conn, source, links):
    """Последующая публикация закрывает старые ожидания, частичная — только принятые ключи."""
    full = source["full_catalog"] or source["kind"] == "openapi"
    current = await conn.execute(
        select(reviews.c.id, reviews.c.source_item_key)
        .where(reviews.c.source_id == source["id"], reviews.c.decision.is_(None))
        .with_for_update()
    )
    ids = defaultdict(list)
    for ident, key in current:
        if key in links:
            ids["superseded"].append(ident)
        elif full:
            ids["expired"].append(ident)
    affected = set()
    for state, group in ids.items():
        for batch in batched(group, 500):
            affected.update(
                await conn.scalars(
                    update(reviews)
                    .where(reviews.c.id.in_(batch))
                    .values(decision=state, decided_at=func.clock_timestamp(), actor="import")
                    .returning(reviews.c.price_list_id)
                )
            )
    for price_id in affected:
        await sync_counts(conn, price_id)
