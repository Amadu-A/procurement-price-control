# app/infrastructure/database/adl_models.py
"""Повторный разбор принятых оригиналов АДЛ без приёмки цен и переидентификации."""

import argparse
import asyncio
import json
import sys

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.adl_models import designation
from app.domain.catalog import fingerprint
from app.infrastructure.database.adl import VERSION
from app.infrastructure.database.adl_names import _parse, _state
from app.infrastructure.database.jobs import Conflict, log
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.schema import jobs, operations, sources
from app.infrastructure.storage import Storage
from app.settings import Settings

_ACTION = "adl_models"
_DETAILS = """
SELECT i.offer_id, i.id AS item_id, p.attributes->>'model' AS card_model,
       md5((to_jsonb(p)#-'{attributes,model}')::text) AS card_check,
       md5((to_jsonb(i)#-'{original_payload,_identity,model}')::text) AS item_check
FROM price_list_items i JOIN price_lists l ON l.id=i.price_list_id AND l.is_current
JOIN supplier_offers o ON o.id=i.offer_id
JOIN products p ON p.id=o.product_id
WHERE i.source_id=:sid AND i.is_primary AND i.original_payload->>'adl'='true'
"""


async def _snapshot(conn, sid, revision):
    docs, rows, stamp = await _state(conn, sid, revision)
    details = {
        x["offer_id"]: x for x in (await conn.execute(text(_DETAILS), dict(sid=sid))).mappings()
    }
    if not docs or not rows or any(r["id"] not in details for r in rows):
        raise Conflict("Не подтверждён состав наблюдений АДЛ")
    data = [dict(r, **details[r["id"]]) for r in rows]
    return docs, data, stamp


def _plan(sid, docs, rows, parsed, stamp):
    if len(parsed) != len(rows) or set(parsed) != {r["key"] for r in rows}:
        raise Conflict("Изменился состав предложений АДЛ")
    records = {r["line_id"]: r for doc in docs for r in doc["records"]}
    targets = []
    for row in rows:
        expected = parsed[row["key"]]
        raw, values = expected["raw"], expected["values"]
        terms = raw["source_terms"]
        lines = [t["line_id"] for t in raw["origins"] + terms["promos"]]
        source = records[(terms["base"] or terms["promos"][0])["line_id"]]
        new = values["model"]
        if (
            raw["signature"] != row["signature"]
            or raw["name"] != row["technical"]
            or row["identity_name"] != raw["name"]
            or row["name"] != values["name"]
            or row["sku"] != values["article"]
            or row["model"] not in (source["name"], new, None)
            or any(designation(records[i]).rule == "unrecognized" for i in lines)
        ):
            raise Conflict(f"Требуется проверка обозначения АДЛ {row['id']}")
        owner = [str(sid), row["key"]]
        anchored = row["anchor"] == owner if row["anchor"] else not row["shared"]
        # Общую карточку с чужим якорем не меняем. Собственные факты предложения
        # обновляются независимо. Не снимаем вручную подтверждённое значение.
        current = row["card_model"]
        card = new if anchored and current in (None, row["model"], source["name"]) else current
        targets.append(
            dict(
                offer_id=str(row["id"]),
                product_id=str(row["product_id"]),
                key=row["key"],
                item_id=row["item_id"],
                sku=row["sku"],
                name=row["name"],
                old=row["model"],
                new=new,
                card_before=current,
                card_after=card,
                shared=row["shared"],
                lines=lines,
                primary=source["line_id"],
            )
        )
    return dict(version=VERSION, before=stamp, targets=targets)


def _checks(rows):
    return [
        (r["id"], r["version_hash"], r["offer_hash"], r["card_check"], r["item_check"])
        for r in rows
    ]


async def _write(conn, targets, undo):
    for table, field, key, path, src, dst in (
        ("price_list_items", "original_payload", "item_id", "{_identity,model}", "old", "new"),
        ("products", "attributes", "product_id", "{model}", "card_before", "card_after"),
    ):
        if undo:
            src, dst = dst, src
        batch = {
            r[key]: dict(id=r[key], prior=r[src], target=r[dst])
            for r in targets
            if r[src] != r[dst]
        }
        if not batch:
            continue
        sql_type = "bigint" if key == "item_id" else "uuid"
        result = await conn.execute(
            text(f"""UPDATE {table} AS t SET {field}=CASE
                WHEN x.target IS NULL THEN t.{field} #- '{path}'
                ELSE jsonb_set(t.{field},'{path}',to_jsonb(x.target)) END
                FROM jsonb_to_recordset(CAST(:batch AS jsonb))
                    AS x(id {sql_type}, prior text, target text)
                WHERE t.id=x.id AND t.{field} #>> '{path}' IS NOT DISTINCT FROM x.prior"""),
            dict(batch=json.dumps(list(batch.values()))),
        )
        if result.rowcount != len(batch):
            raise Conflict("Данные АДЛ изменились перед записью")


async def reparse(
    conn: AsyncConnection,
    storage: Storage,
    settings: Settings,
    action: str,
    proof: str = "",
    saved: dict | None = None,
) -> dict:
    """Применение привязано к проверенному плану, откат — к сохранённому снимку."""
    if action not in {"preview", "apply", "undo"}:
        raise ValueError("Неизвестный шаг")
    source = select(sources.c.id, sources.c.revision).where(sources.c.adapter == "adl")
    if action != "preview":
        await catalog_lock(conn)
        source = source.with_for_update()
    sid, revision = (await conn.execute(source)).one()
    if await conn.scalar(
        select(jobs.c.id).where(jobs.c.source_id == sid, jobs.c.status.in_(("queued", "running")))
    ):
        raise Conflict("Не завершено задание АДЛ")
    docs, rows, stamp = await _snapshot(conn, sid, revision)
    parsed, _, _ = await asyncio.to_thread(_parse, docs, storage, settings)
    current = _plan(sid, docs, rows, parsed, stamp)
    undo = action == "undo"
    plan = current
    if undo:
        journal = await conn.scalar(
            select(operations.c.details)
            .where(operations.c.action == _ACTION, operations.c.source_id == sid)
            .order_by(operations.c.id.desc())
            .limit(1)
        )
        if (
            not journal
            or journal["action"] != "apply"
            or not saved
            or journal["after"] != stamp
            or proof != stamp
            or journal["proof"] != fingerprint(saved)
        ):
            raise Conflict("Снимок возврата АДЛ не подтверждён")
        plan = saved
    digest = fingerprint(plan)
    targets = plan["targets"]
    summary = dict(
        checked=len(rows),
        products=len({r["product_id"] for r in rows}),
        shared=sum(r["shared"] for r in rows),
        facts_changed=sum(t["old"] != t["new"] for t in targets),
        cards_changed=len(
            {t["product_id"] for t in targets if t["card_before"] != t["card_after"]}
        ),
        without_model=sum(t["new"] is None for t in targets),
        before=stamp,
        proof=digest,
        action=action,
        version=VERSION,
    )
    if action == "preview":
        return dict(summary, plan=plan)
    if not undo and proof != digest:
        raise Conflict("Не совпадает проверенный план моделей АДЛ")
    if not (summary["facts_changed"] or summary["cards_changed"]):
        return dict(summary, after=stamp)
    await _write(conn, targets, undo)
    _, actual, after = await _snapshot(conn, sid, revision)
    cards = {
        t["product_id"]: t["card_before" if undo else "card_after"]
        for t in targets
        if t["card_before"] != t["card_after"]
    }
    if (
        _checks(actual) != _checks(rows)
        or (undo and after != plan["before"])
        or any(
            r["model"] != t["old" if undo else "new"]
            or r["card_model"] != cards.get(t["product_id"], t["card_before"])
            for r, t in zip(actual, targets, strict=True)
        )
    ):
        raise Conflict("Не подтверждено адресное изменение моделей АДЛ")
    result = dict(summary, after=after)
    await log(conn, _ACTION, "adl", "succeeded", source_id=sid, details=result)
    return result


async def _main(action: str, proof: str):
    from app.composition.container import Container

    saved = json.load(sys.stdin)["plan"] if action == "undo" else None
    app = Container(Settings())
    try:
        await app.terms.pin()
        async with app.engine.begin() as conn:
            if action == "preview":
                await conn.execute(
                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                )
            result = await reparse(conn, app.storage, app.settings, action, proof, saved)
        print(json.dumps(result, ensure_ascii=False))
    finally:
        await app.engine.dispose()


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("preview", "apply", "undo"))
    cli.add_argument("proof", nargs="?", default="")
    args = cli.parse_args()
    asyncio.run(_main(args.action, args.proof))
