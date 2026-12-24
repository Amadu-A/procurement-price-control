# app/infrastructure/database/adl_names.py
"""Адресное переименование АДЛ из принятых файлов. Не создаёт публикаций и цен."""

import argparse
import asyncio
import json

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.adl_offers import section_reason
from app.domain.catalog import fingerprint
from app.infrastructure.database.active_offers import active_offer_sql
from app.infrastructure.database.adl import _collect, _records, source_record
from app.infrastructure.database.jobs import Conflict, log
from app.infrastructure.database.product_identity import ProductIdentityRepository, catalog_lock
from app.infrastructure.database.schema import adl_files, jobs, operations, sources
from app.infrastructure.database.source_conflicts import incoming_row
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
    index = {x["line_id"]: x for doc in documents.values() for x in doc["records"]}
    for item in parsed.rows:
        terms = item["raw"]["source_terms"]
        line = index[(terms["base"] or terms["promos"][0])["line_id"]]
        item["previous_title"] = line.get("display") or line["name"]
        item["section"] = line.get("sheet") or line.get("pdf_section")
    return {r["source_key"]: r for r in parsed.rows}, cached, rows


async def _matches(conn, settings, source, parsed, rows):
    """Два штатных плана на тех же исполнениях. Переименование не переносит связи."""
    identity = ProductIdentityRepository(conn.engine, settings.import_batch_size)

    async def targets(previous):
        incoming = []
        for row in rows:
            key = row["key"]
            item = parsed[key]
            if previous:
                item = dict(item, values=dict(item["values"], name=row["name"]))
            incoming.append(incoming_row(source, key, item))
        plan, _ = await identity.plan(conn, incoming, source)
        return {key[1]: target for key, target in plan.targets.items()}

    before, after = await targets(True), await targets(False)
    for row in rows:
        key = row["key"]
        row.update(match_before=before[key], match_after=after[key])
        row["review"] = before[key] != after[key] or after[key] != row["product_id"]


def _titles(row, expected, sid, restore):
    values, raw = expected["values"], expected["raw"]
    old, full = raw["name"], values["name"]
    block = expected["previous_title"]
    if (
        row["signature"] != raw["signature"]
        or row["technical"] != old
        or row["identity_name"] != old
        or row["model"] != values["model"]
        or row["sku"] != values["article"]
        or row["name"] not in (old, block, full)
    ):
        raise Conflict(f"Не подтверждена исходная строка АДЛ {row['id']}")
    name = full
    if restore is not None:
        name = {"technical": old, "full": full, "block": block}[
            restore.get(str(row["id"]), "block")
        ]
    owner = row["anchor"] == [str(sid), row["key"]] if row["anchor"] else not row["shared"]
    card = name if owner and row["card"] == row["name"] else row["card"]
    terms = raw["source_terms"]
    line = terms["base"] or terms["promos"][0]
    prior = "block" if row["name"] == block else "technical" if row["name"] == old else "full"
    return dict(
        row,
        target=name,
        target_card=card,
        line_id=line["line_id"],
        prior=prior,
        section=expected["section"],
        reason=section_reason(expected["section"], block),
        block=block,
    )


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
    query = select(sources).where(sources.c.adapter == "adl")
    source = dict((await conn.execute(query)).mappings().one())
    sid, revision = source["id"], source["revision"]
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
    journal = None
    if action != "preview":
        # Разбор книг и PDF не держит общую блокировку публикации каталога.
        await catalog_lock(conn)
        locked = (await conn.execute(query.with_for_update())).mappings().one()
        if (
            locked != source
            or (await _state(conn, sid, revision))[2] != state
            or await conn.scalar(
                select(jobs.c.id).where(
                    jobs.c.source_id == sid, jobs.c.status.in_(("queued", "running"))
                )
            )
        ):
            raise Conflict("Снимок АДЛ изменился во время проверки")
    if undo:
        journal = await conn.scalar(
            select(operations.c.details)
            .where(operations.c.action == _ACTION, operations.c.source_id == sid)
            .order_by(operations.c.id.desc())
            .limit(1)
        )
        if (
            not journal
            or journal.get("action") != "apply"
            or proof != journal.get("after")
            or state != proof
            or "restore" not in journal
        ):
            raise Conflict("Снимок после переименования изменился")
        cached = {k: v for k, v in cached.items() if str(k) in journal["converted"]}
    restore = journal["restore"] if journal else None
    rows = [_titles(r, parsed[r["key"]], sid, restore) for r in current]
    if journal:
        preserve = set(journal["preserve"])
        for row in rows:
            if str(row["id"]) in preserve:
                row["target_card"] = row["card"]
    else:
        await _matches(conn, settings, source, parsed, rows)
    summary = dict(
        checked=len(rows),
        review=sum(r.get("review", False) for r in rows),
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
    if not undo and (not proof or proof != fingerprint([state, rows, lines])):
        raise Conflict("Не совпадает проверенный план АДЛ")
    if not any(summary[k] for k in ("offers_changed", "cards_changed", "files_changed")):
        return dict(summary, after=state)
    if not undo:
        # В журнале только исключения из прежнего формата «блок + позиция».
        summary.update(
            restore={str(r["id"]): r["prior"] for r in rows if r["prior"] != "block"},
            preserve=[
                str(r["id"]) for r in rows if r["card"] != r["name"] and r["card"] == r["target"]
            ],
            converted=[
                str(d["id"])
                for d in docs
                if d["id"] in cached and d["records"] != cached[d["id"]][1]
            ],
        )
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
