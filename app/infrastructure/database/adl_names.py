# app/infrastructure/database/adl_names.py
"""Адресное переименование АДЛ из принятых файлов. Не создаёт публикаций и цен."""

import argparse
import asyncio
import json

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.catalog import fingerprint
from app.infrastructure.database.active_offers import active_offer_sql
from app.infrastructure.database.adl import _collect, _records, source_record
from app.infrastructure.database.jobs import Conflict, log
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.schema import adl_files, jobs, operations, sources
from app.infrastructure.storage import Storage, digest
from app.settings import Settings

_ACTION = "adl_titles"
_ROWS = f"""
SELECT o.id, o.product_id, o.source_item_key AS key, o.current_version_id AS version,
       o.supplier_article AS sku, o.original_name AS name, p.name AS card,
       p.attributes->'identity_anchor' AS anchor,
       EXISTS(SELECT 1 FROM supplier_offers x WHERE x.product_id=p.id AND x.id<>o.id) AS shared,
       i.original_payload->>'signature' AS signature, i.original_payload->>'name' AS technical,
       i.original_payload->'_identity'->>'model' AS model,
       i.original_payload->'_identity'->>'name' AS identity_name,
       md5((to_jsonb(o)-'original_name')::text) AS offer_hash,
       md5((to_jsonb(p)-'name')::text) AS product_hash,
       md5(to_jsonb(v)::text) AS version_hash, md5(to_jsonb(i)::text) AS observation_hash
FROM supplier_offers o JOIN products p ON p.id=o.product_id
JOIN suppliers s ON s.id=o.supplier_id JOIN supplier_sources src ON src.id=o.source_id
JOIN offer_versions v ON v.id=o.current_version_id
LEFT JOIN price_lists l ON l.source_id=o.source_id AND l.is_current
LEFT JOIN price_list_items i ON i.price_list_id=l.id AND i.offer_id=o.id AND i.is_primary
WHERE o.source_id=:sid AND {active_offer_sql()} ORDER BY o.id
"""


def _parse(publications, storage: Storage, settings: Settings):
    """Проверяем полное совпадение исходных строк, включая PDF и ручные привязки."""
    documents, cached, rows = {}, {}, []
    for doc in publications:
        path = storage.path(doc["path"])
        if digest(path) != doc["sha256"]:
            raise Conflict("Не совпадает контрольная сумма оригинала АДЛ")
        fresh = _records(path, doc["item"], settings)
        legacy = [source_record(r) for r in fresh]
        if doc["records"] not in (legacy, fresh):
            raise Conflict(f"Изменились исходные поля серии {doc['series']}")
        documents[doc["series"]] = dict(doc, records=fresh)
        if fresh != legacy:
            cached[doc["id"]] = legacy, fresh
        for line in fresh:
            if "sheet" in line:
                rows.append(
                    {
                        k: line[k]
                        for k in (
                            "file",
                            "sheet",
                            "row",
                            "line_id",
                            "sku",
                            "name",
                            "item_display",
                            "display",
                            "skip",
                        )
                    }
                )
    # Дата нужна лишь для сборки в памяти. Тарифы и курс не записываются.
    day = max(d["received_at"].date() for d in publications)
    parsed = _collect(documents, None, day)
    return {r["source_key"]: r for r in parsed.rows}, cached, rows


def _titles(row, expected, sid, undo):
    values, raw = expected["values"], expected["raw"]
    old, full = raw["name"], values["name"]
    if (
        row["signature"] != raw["signature"]
        or row["technical"] != old
        or row["identity_name"] != old
        or row["model"] != values["model"]
        or row["sku"] != values["article"]
        or row["name"] not in (old, full)
    ):
        raise Conflict(f"Не подтверждена исходная строка АДЛ {row['id']}")
    name = old if undo else full
    owner = row["anchor"] == [str(sid), row["key"]] if row["anchor"] else not row["shared"]
    card = name if owner and row["card"] == row["name"] else row["card"]
    base = raw["source_terms"]["base"] or {}
    return dict(row, target=name, target_card=card, line_id=base.get("line_id"))


async def _write(conn, sid, rows, documents, cached, undo):
    payload = json.dumps(rows, default=str)
    for relation, field, key, src, dst in (
        ("supplier_offers", "original_name", "id", "name", "target"),
        ("products", "name", "product_id", "card", "target_card"),
    ):
        changed = await conn.execute(
            text(f"""UPDATE {relation} t SET {field}=x.{dst}
                FROM jsonb_to_recordset(CAST(:payload AS jsonb))
                    AS x({key} uuid, {src} text, {dst} text)
                WHERE t.id=x.{key} AND t.{field}=x.{src} AND x.{src}<>x.{dst}"""),
            dict(payload=payload),
        )
        if changed.rowcount != sum(r[src] != r[dst] for r in rows):
            raise Conflict("Изменились названия АДЛ во время записи")
    for doc in documents:
        if doc["id"] in cached:
            records = cached[doc["id"]][0 if undo else 1]
            if doc["records"] != records:
                await conn.execute(
                    update(adl_files)
                    .where(
                        adl_files.c.id == doc["id"],
                        adl_files.c.source_id == sid,
                        adl_files.c.is_current,
                    )
                    .values(records=records)
                )


async def _state(conn, sid, revision):
    docs = (
        (
            await conn.execute(
                select(adl_files)
                .where(adl_files.c.source_id == sid, adl_files.c.is_current)
                .order_by(adl_files.c.series)
            )
        )
        .mappings()
        .all()
    )
    rows = (await conn.execute(text(_ROWS), dict(sid=sid))).mappings().all()
    return (
        docs,
        rows,
        fingerprint([sid, revision, [dict(d) for d in docs], [dict(r) for r in rows]]),
    )


async def rename(
    conn: AsyncConnection, storage: Storage, settings: Settings, action: str, proof: str = ""
) -> dict:
    """Повторно проверяем снимок под блокировкой. Возврат допустим только сразу на результате."""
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
    docs, current, state = await _state(conn, sid, revision)
    if not docs or not current:
        raise Conflict("Нет действующего каталога АДЛ")
    parsed, cached, lines = await asyncio.to_thread(_parse, docs, storage, settings)
    if set(parsed) != {r["key"] for r in current} or len(parsed) != len(current):
        raise Conflict("Изменился состав предложений АДЛ")
    undo = action == "undo"
    rows = [_titles(r, parsed[r["key"]], sid, undo) for r in current]
    summary = dict(
        checked=len(rows),
        products=len({r["product_id"] for r in rows}),
        shared=sum(r["shared"] for r in rows),
        offers_changed=sum(r["name"] != r["target"] for r in rows),
        cards_changed=sum(r["card"] != r["target_card"] for r in rows),
        files_changed=sum(
            d["id"] in cached and d["records"] != cached[d["id"]][0 if undo else 1] for d in docs
        ),
        before=state,
    )
    if action == "preview":
        return dict(summary, proof=fingerprint([state, rows, lines]), offers=rows, lines=lines)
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
            or proof != journal["after"]
            or state != proof
        ):
            raise Conflict("Снимок после переименования изменился")
    elif not proof or proof != fingerprint([state, rows, lines]):
        raise Conflict("Не совпадает проверенный план АДЛ")
    if not any(summary[k] for k in ("offers_changed", "cards_changed", "files_changed")):
        return dict(summary, after=state)
    # Обратная сборка должна восстановить ровно одно исходное состояние.
    if not undo and (
        any(d["id"] in cached and d["records"] != cached[d["id"]][0] for d in docs)
        or any(r["name"] != r["technical"] for r in rows)
    ):
        raise Conflict("Частично переименованный каталог АДЛ требует отдельной сверки")
    await _write(conn, sid, rows, docs, cached, undo)
    saved, actual, after = await _state(conn, sid, revision)
    wanted = [
        dict(r, name=t["target"], card=t["target_card"]) for r, t in zip(current, rows, strict=True)
    ]
    if actual != wanted or any(
        d["id"] in cached and d["records"] != cached[d["id"]][0 if undo else 1] for d in saved
    ):
        raise Conflict("Не подтверждена запись всех наименований")
    if undo and after != journal["before"]:
        raise Conflict("Не подтверждён точный возврат АДЛ")
    result = dict(summary, after=after, action=action)
    await log(conn, _ACTION, "adl", "succeeded", source_id=sid, details=result)
    return result


async def _main(action: str, proof: str):
    from app.composition.container import Container

    app = Container(Settings())
    try:
        await app.terms.pin()
        async with app.engine.begin() as conn:
            if action == "preview":
                await conn.execute(
                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                )
            result = await rename(conn, app.storage, app.settings, action, proof)
        print(json.dumps(result, default=str, ensure_ascii=False))
    finally:
        await app.engine.dispose()


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("preview", "apply", "undo"))
    cli.add_argument("proof", nargs="?", default="")
    args = cli.parse_args()
    asyncio.run(_main(args.action, args.proof))
