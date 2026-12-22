# app/infrastructure/database/identity_review.py
"""Адресная сверка независимых групп из аудита. Вход не задаёт целевые UUID или SQL."""

import argparse
import asyncio
import json
from itertools import combinations
from pathlib import Path
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.composition.container import Container
from app.domain.catalog import fingerprint
from app.domain.product_identity import Evidence, conflict
from app.infrastructure.database.characteristics import skip_retag
from app.infrastructure.database.jobs import Conflict, log
from app.infrastructure.database.product_identity import (
    _LOAD,
    ProductIdentityRepository,
    catalog_lock,
)
from app.infrastructure.database.rosma_rollback import _snapshot, restore_rows, save_plan
from app.infrastructure.database.rosma_run import _build, _exclusive, _guard, _load
from app.infrastructure.database.schema import operations
from app.settings import Settings

_ACTOR = "identity-review"


def _scope(selected: dict) -> set[UUID]:
    ids = set()
    for item in selected.values():
        members = {UUID(x) for x in item["cards"]}
        if (
            item["action"] not in ("split", "merge")
            or len(members) != (1 if item["action"] == "split" else 2)
            or ids.intersection(members)
            or not item["reason"]
        ):
            raise Conflict("Пересекающиеся или неоднозначные адресные группы")
        ids.update(members)
    if not ids:
        raise Conflict("Нет согласованных групп")
    return ids


def _facts(row: dict) -> dict:
    own = dict(row["facts"] or {})
    own.update(
        name=row["original_name"],
        article=row["supplier_article"],
        mpn=row["mpn_raw"],
        brand=row["original_brand"],
        manufacturer=row["original_manufacturer"],
    )
    return own


def _validate(selected, records, plan):
    """Требует полного состава групп и независимых свидетельств для обеих сторон."""
    seen = set()
    if plan.replaced:
        raise Conflict("Нельзя заменять товар при сверке")
    for group, item in selected.items():
        ids = {UUID(x) for x in item["members"]}
        before = {UUID(x) for x in item["cards"]}
        if (
            ids - seen != ids
            or not ids.issubset(records)
            or {records[i]["product_id"] for i in ids} != before
        ):
            raise Conflict(f"{group} — изменились связи предложений")
        seen.update(ids)
        if (
            len(item["ids"]) != 2
            or len(set(item["ids"])) != 2
            or not {UUID(i) for i in item["ids"]} <= ids
        ):
            raise Conflict(f"{group} — неполная пара")
        pair = [records[UUID(i)] for i in item["ids"]]
        after = {plan.moves.get(i, records[i]["product_id"]) for i in ids}
        a, b = [Evidence.from_values(_facts(x)) for x in pair]
        if item["action"] == "merge":
            codes = [r.values.get("article") for r in (a, b)]
            if (
                len(ids) != 2
                or not codes[0]
                or len(codes[0]) < 4
                or codes[0] != codes[1]
                or not a.values.get("brand")
                or a.values["brand"] != b.values.get("brand")
                or pair[0]["supplier_id"] == pair[1]["supplier_id"]
                or conflict(a, b)
                or len(after) != 1
                or not after < before
                or not before - after <= plan.redirects.keys()
            ):
                raise Conflict(
                    f"{group} — нет подтверждения полного артикула, продавцов и исполнения"
                )
        else:
            if (
                len(after) != 2
                or not before < after
                or conflict(a, b) not in {"pn", "dn", "width", "depth", "length", "power"}
            ):
                raise Conflict(f"{group} — разделение не подтверждено")
            for x, y in combinations(ids, 2):
                first, second = records[x], records[y]
                if plan.moves.get(x, first["product_id"]) == plan.moves.get(
                    y, second["product_id"]
                ) and conflict(
                    Evidence.from_values(_facts(first)), Evidence.from_values(_facts(second))
                ):
                    raise Conflict(f"{group} — конфликт оставшихся соседей")
    if seen != records.keys():
        raise Conflict("Обнаружены неучтённые соседи")


async def _calculate(conn: AsyncConnection, selected: dict, lock: bool):
    scope = _scope(selected)
    before = await _snapshot(conn, sorted(map(str, scope)), lock)
    offers = {r["id"]: r for r in json.loads(before["supplier_offers"])}
    for group, item in selected.items():
        for ident, version in zip(item["ids"], item["versions"], strict=True):
            if offers.get(ident, {}).get("current_version_id") != version:
                raise Conflict(f"{group} — изменилась версия цены")
    rows = (
        await conn.execute(
            text(_LOAD + " WHERE o.product_id=ANY(CAST(:scope AS uuid[]))"), dict(scope=list(scope))
        )
    ).mappings()
    records = {r["id"]: dict(r) for r in rows}
    values = {k: _facts(r) for k, r in records.items()}
    plan, cards = await ProductIdentityRepository(conn.engine, 500).plan(
        conn, product_ids=scope, preview_identity=values
    )
    _validate(selected, records, plan)
    proof = dict(
        rows=fingerprint(sorted(values.items())),
        source=fingerprint(before),
        groups=fingerprint(selected),
        moves=sorted([str(k), str(v) if v in scope else "split"] for k, v in plan.moves.items()),
        redirects={str(k): str(v) for k, v in plan.redirects.items()},
    )
    return scope, before, records, plan, cards, proof


async def review(conn: AsyncConnection, folder: Path, *, apply: bool = False) -> dict:
    """Обязательная повторная сверка плана и всех версий под блокировкой перед записью."""
    await conn.execute(text("SET LOCAL TIME ZONE 'UTC'"))
    selected = _load(folder / "approved.json")
    if apply:
        await catalog_lock(conn)
        if await conn.scalar(
            text(
                "SELECT EXISTS(SELECT 1 FROM processing_jobs WHERE status IN ('queued','running'))"
            )
        ):
            raise Conflict("Идёт обработка каталога")
    scope, before, records, plan, cards, proof = await _calculate(conn, selected, apply)
    stamp = dict(build=_build(), proof=proof)
    path = folder / "review.json"
    if not apply:
        if path.exists() and _load(path) != stamp:
            raise Conflict("Для изменившихся данных нужен новый каталог")
        if not path.exists():
            save_plan(path, stamp)
        return dict(
            groups=len(selected),
            moves=len(plan.moves),
            redirects=len(plan.redirects),
            stamp=fingerprint(stamp),
        )
    if not path.exists() or _load(path) != stamp:
        raise Conflict("Сначала выполните preview. Данные и версия должны совпадать")
    created = plan.cards.keys() - scope
    scope_all = scope | created
    prices = await _guard(conn, scope, [])
    result = dict(
        stamp=fingerprint(stamp),
        groups=len(selected),
        moves=len(plan.moves),
        redirects=len(plan.redirects),
        created=len(created),
    )
    payload = dict(
        schema=1,
        stamp=stamp,
        before=before,
        scope=sorted(map(str, scope)),
        created=sorted(map(str, created)),
        moves={str(k): [str(records[k]["product_id"]), str(v)] for k, v in plan.moves.items()},
    )
    journal = folder / f"return-{fingerprint(payload)}.json"
    save_plan(journal, payload)
    repo = ProductIdentityRepository(conn.engine, 500)
    with skip_retag():
        await repo.apply(conn, plan, cards, _ACTOR)
    after = await _snapshot(conn, sorted(map(str, scope_all)), True)
    if prices != await _guard(conn, scope_all, []):
        raise Conflict("Изменились версии цен или извлечения")
    for r in json.loads(after["supplier_offers"]):
        k = UUID(r["id"])
        if str(plan.moves.get(k, records[k]["product_id"])) != r["product_id"]:
            raise Conflict("Итоговые связи не соответствуют плану")
    repeated, _ = await repo.plan(
        conn,
        product_ids=scope_all - plan.redirects.keys(),
        preview_identity={k: _facts(r) for k, r in records.items()},
    )
    if repeated.moves or repeated.redirects or repeated.replaced:
        raise Conflict("Повторный расчёт изменяет связи")
    result.update(
        journal=journal.name,
        snapshot=fingerprint(payload),
        after=fingerprint(after),
        repeat_moves=0,
    )
    await log(conn, "review_apply", _ACTOR, "succeeded", details=result)
    return result


async def undo(conn: AsyncConnection, path: Path) -> dict:
    """При расхождении с журналом блокирует возврат. Выделенные UUID остаются архивными."""
    await catalog_lock(conn)
    await conn.execute(text("SET LOCAL TIME ZONE 'UTC'"))
    data = _load(path)
    digest = fingerprint(data)
    row = await conn.scalar(
        select(operations.c.details)
        .where(
            operations.c.action.in_(("review_apply", "review_undo")),
            operations.c.details["snapshot"].astext == digest,
        )
        .order_by(operations.c.id.desc())
        .limit(1)
    )
    if not row:
        raise Conflict("Неизвестный журнал возврата")
    if row.get("restored"):
        return row
    ids = data["scope"] + data["created"]
    current = await _snapshot(conn, ids, True)
    if fingerprint(current) != row["after"]:
        raise Conflict("После записи изменились затронутые данные")
    await restore_rows(conn, data["before"], current)
    for pid in data["created"]:
        anchors = {src for src, target in data["moves"].values() if target == pid}
        if len(anchors) != 1:
            raise Conflict("Неоднозначная исходная карточка")
        await conn.execute(
            text("""UPDATE products SET archived_at=now(),
            attributes=attributes||jsonb_build_object('merged_into',CAST(:anchor AS text))
            WHERE id=:pid"""),
            dict(pid=UUID(pid), anchor=anchors.pop()),
        )
    check = await _snapshot(conn, ids, True)
    for table, raw in data["before"].items():
        if [
            x
            for x in json.loads(check[table])
            if table != "products" or x["id"] not in data["created"]
        ] != json.loads(raw):
            raise Conflict("Не подтверждён возврат связей")
    result = dict(snapshot=digest, restored=True)
    await log(conn, "review_undo", _ACTOR, "succeeded", details=result)
    return result


async def _execute(action: str, path: Path):
    c = Container(Settings())
    try:
        await c.terms.pin()
        with _exclusive(path if action != "undo" else path.parent):
            async with c.engine.begin() as conn:
                result = (
                    await undo(conn, path)
                    if action == "undo"
                    else await review(conn, path, apply=action == "apply")
                )
        print(json.dumps(result, ensure_ascii=False))
    finally:
        await c.engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("preview", "apply", "undo"))
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    asyncio.run(_execute(args.action, args.path))
