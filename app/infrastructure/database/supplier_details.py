# app/infrastructure/database/supplier_details.py
"""Проверка принятой книги, адресное применение и возврат по подписанному снимку."""

import argparse
import asyncio
import json
import sys
from collections import Counter
from uuid import UUID

from sqlalchemy import select, text

from app.domain.catalog import fingerprint, json_value
from app.domain.valtec import public_source
from app.infrastructure.database.characteristics import refresh_products, skip_retag
from app.infrastructure.database.jobs import Conflict, log
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.schema import operations, price_lists, sources
from app.infrastructure.database.supplier_sheet import parse
from app.infrastructure.database.valtec import CONDITIONS, pairs
from app.settings import Settings

_STATE = f"""
SELECT o.id, o.source_item_key AS key, o.product_id, o.original_name AS name,
  o.supplier_article AS article, o.is_available_in_source AS active, o.source_details AS detail,
  o.current_version_id AS version, p.name AS card, p.attributes->'identity_anchor' AS anchor,
  EXISTS (SELECT FROM supplier_offers x WHERE x.product_id=p.id AND x.id<>o.id) AS shared,
  i.price_list_id AS file, i.id AS observation, i.sheet_name AS sheet, i.row_number AS num,
  {CONDITIONS} AS conditions, md5(to_jsonb(v)::text) AS commercial,
  md5((to_jsonb(o)-'source_details'-'original_name'-'is_available_in_source')::text) AS relation,
  md5(to_jsonb(p)::text) AS card_hash, md5(to_jsonb(i)::text) AS raw_hash
FROM supplier_offers o JOIN products p ON p.id=o.product_id
JOIN offer_versions v ON v.id=o.current_version_id
JOIN LATERAL (SELECT h.* FROM price_list_items h
 WHERE h.offer_id=o.id AND h.id>=o.identity_from_item AND h.is_primary AND h.price_list_id IS NOT NULL
 ORDER BY h.id DESC LIMIT 1) i ON true
WHERE o.source_id=:sid AND p.archived_at IS NULL
 AND (o.is_available_in_source OR o.source_details ? 'successor')
ORDER BY o.id
"""


async def state(conn, sid):
    source = (await conn.execute(select(sources).where(sources.c.id == sid))).mappings().one()
    rows = [dict(r) for r in (await conn.execute(text(_STATE), {"sid": sid})).mappings()]
    count = await conn.scalar(
        text(
            "SELECT count(*) FROM supplier_offers WHERE source_id=:sid AND is_available_in_source"
        ),
        {"sid": sid},
    )
    if not rows or sum(r["active"] for r in rows) != count:
        raise Conflict("Не для всех предложений найдено исходное наблюдение")
    files = [
        dict(r)
        for r in (
            await conn.execute(
                select(price_lists)
                .where(
                    price_lists.c.source_id == sid,
                    price_lists.c.accepted_at.is_not(None),
                    price_lists.c.id.in_({r["file"] for r in rows}),
                )
                .order_by(price_lists.c.id)
            )
        ).mappings()
    ]
    if sum(f["is_current"] for f in files) != 1:
        raise Conflict("Нет единственного действующего выпуска")
    return source, files, rows, fingerprint([source["revision"], files, rows])


async def inspect_rows(conn, files, rows, books):
    owners = {r["key"]: r for r in rows}
    trace = []
    links = {}
    for file in files:
        parsed = books[file["id"]]
        items = {
            (r["sheet_name"], r["row_number"]): r
            for r in (
                await conn.execute(
                    text("""
            SELECT offer_id,source_item_key,sheet_name,row_number,is_primary,original_payload
            FROM price_list_items WHERE price_list_id=:pl"""),
                    dict(pl=file["id"]),
                )
            ).mappings()
        }
        if len(items) != len(parsed.rows):
            raise Conflict("Число строк отличается от принятой книги")
        for entry in parsed.rows:
            fields = entry["source_details"]
            pos = (entry["sheet"], entry["row"])
            item = items.pop(pos, None)
            key = entry["source_key"]
            if not item or key != item["source_item_key"]:
                raise Conflict(f"Не совпадает ключ строки {pos}")
            old = item["original_payload"]
            if any(
                old.get(k) != entry["raw"].get(k)
                for k in (
                    "name",
                    "article",
                    "technical_characteristics",
                    "source_group",
                    "source_cells",
                    "price_cell",
                    "source_terms",
                    "param",
                    "listed_price",
                )
            ):
                raise Conflict(f"Изменились исходные поля строки {pos}")
            owner = owners.get(key)
            if owner and item["offer_id"] != owner["id"]:
                raise Conflict(f"Сменилась привязка предложения {pos}")
            if owner and owner["file"] == file["id"] and item["is_primary"]:
                if key in links or pos != (owner["sheet"], owner["num"]):
                    raise Conflict(f"Неверное основное наблюдение {pos}")
                links[key] = entry
            trace.append(
                dict(
                    file=file["id"],
                    sheet=fields["sheet"],
                    row=entry["row"],
                    group=fields.get("group"),
                    group_cell=fields.get("group_cell"),
                    cell=fields["cell"],
                    key=key,
                    offer=item["offer_id"],
                    card=owner and owner["product_id"],
                    old=owner and owner["name"],
                    proposed=entry["values"]["name"],
                    primary=item["is_primary"],
                    check="проверено",
                )
            )
    if links.keys() != owners.keys():
        raise Conflict("Изменился набор ключей предложений")
    return trace, links


def targets(rows, links, sid):
    cards = {}
    changes = []
    for r in rows:
        rec = links[r["key"]]
        detail = rec["source_details"]
        name = rec["values"]["name"]
        if r["name"] not in (detail["name"], name) and not r["detail"]:
            raise Conflict(f"Название изменено отдельно от прайса {r['id']}")
        active = not detail.get("successor")
        if (r["name"], r["active"], r["detail"]) != (name, active, detail):
            changes.append(
                dict(
                    id=r["id"],
                    product_id=r["product_id"],
                    old=r["name"],
                    previous=r["detail"],
                    available=r["active"],
                    name=name,
                    detail=detail,
                    active=active,
                )
            )
        anchor = r["anchor"] == [str(sid), r["key"]] if r["anchor"] else not r["shared"]
        if anchor and r["card"] == r["name"]:
            dest = links[detail["successor"]]["values"]["name"] if not active else name
            if r["card"] != dest:
                cards[r["product_id"]] = dict(id=r["product_id"], old=r["card"], name=dest)
    return changes, list(cards.values())


async def preview(conn, app, sid, profile):
    source, files, rows, before = await state(conn, sid)
    if not (
        (profile == "gazovik" and source["config"].get("parser") == "gazovik_xlsx")
        or (profile == "valtec" and public_source(source))
    ):
        raise Conflict("Не тот профиль прайса")
    books = await asyncio.to_thread(
        parse, profile, files, source["config"], app.storage, app.settings
    )
    trace, links = await inspect_rows(conn, files, rows, books)
    if profile == "valtec":
        pairs(rows, links, next(f["id"] for f in files if f["is_current"]))
        for t in trace:
            if t["key"] in links:
                t["current_name"] = links[t["key"]]["values"]["name"]
    changes, cards = targets(rows, links, sid)
    attributes = []
    if profile == "valtec" and changes:
        attributes = [
            dict(id=k, attributes=a)
            for k, a in await conn.execute(
                text("""
        SELECT id,attributes::text FROM products WHERE id=ANY(CAST(:ids AS uuid[])) ORDER BY id
        """),
                dict(ids=list({c["product_id"] for c in changes})),
            )
        ]
    summary = dict(
        offers=len(rows),
        active=sum(r["active"] for r in rows),
        products=len({r["product_id"] for r in rows}),
        shared=sum(r["shared"] for r in rows),
        observations=len(trace),
        changed=len(changes),
        cards=len(cards),
        names=sum(c["old"] != c["name"] for c in changes),
        disabled=sum(not c["active"] for c in changes),
        sheets=len({r["sheet"] for r in trace}),
        blocks=len({(r["sheet"], r["group_cell"]) for r in trace}),
        rules=Counter(e["source_details"].get("rule", "") for e in links.values()),
    )
    plan = json_value(
        dict(
            profile=profile,
            sid=sid,
            before=before,
            attributes=attributes,
            changes=changes,
            cards=cards,
            summary=summary,
            trace=trace,
            rows=rows,
        )
    )
    return dict(plan, proof=fingerprint(plan))


async def write(conn, plan, undo):
    changes = plan["changes"]
    cards = plan["cards"]
    if undo:
        changes = [
            dict(c, name=c["old"], detail=c["previous"], active=c["available"]) for c in changes
        ]
        cards = [dict(c, name=c["old"]) for c in cards]
    for sql, batch in (
        (
            """
        UPDATE supplier_offers o SET original_name=r.name, source_details=r.detail,
          is_available_in_source=r.active
        FROM jsonb_to_recordset(CAST(:data AS jsonb)) r(id uuid,name text,detail jsonb,active boolean)
        WHERE o.id=r.id AND o.source_id=:sid""",
            changes,
        ),
        (
            """
        UPDATE products p SET name=r.name FROM jsonb_to_recordset(CAST(:data AS jsonb))
        r(id uuid,name text) WHERE p.id=r.id""",
            cards,
        ),
    ):
        if batch and (
            await conn.execute(text(sql), dict(data=json.dumps(batch), sid=UUID(plan["sid"])))
        ).rowcount != len(batch):
            raise Conflict("Не совпало число обновлённых строк")
    ids = sorted({UUID(r["product_id"]) for r in changes} | {UUID(c["id"]) for c in cards})
    if not ids:
        return
    if plan["attributes"]:
        if undo:
            await conn.execute(
                text("""
                UPDATE products p SET attributes=r.attributes::jsonb
                FROM jsonb_to_recordset(CAST(:data AS jsonb)) r(id uuid,attributes text)
                WHERE p.id=r.id"""),
                dict(data=json.dumps(plan["attributes"])),
            )
        else:
            with skip_retag():
                await refresh_products(conn, ids)
    await conn.execute(
        text("""
        INSERT INTO product_index_changes(product_id)
        SELECT unnest(CAST(:ids AS uuid[])) ORDER BY 1
        ON CONFLICT(product_id) DO UPDATE SET changed_at=clock_timestamp()
    """),
        dict(ids=ids),
    )


async def apply(conn, app, plan, *, undo=False):
    proof = plan["proof"]
    if fingerprint({k: v for k, v in plan.items() if k != "proof"}) != proof:
        raise Conflict("Контрольная сумма плана нарушена")
    sid = UUID(plan["sid"])
    profile = plan["profile"]
    action = f"{profile}_details"
    if not undo and (await preview(conn, app, sid, profile))["proof"] != proof:
        raise Conflict("План устарел, повторите проверку")
    await conn.execute(text("SET LOCAL lock_timeout='10s'"))
    await catalog_lock(conn)
    await conn.execute(select(sources.c.id).where(sources.c.id == sid).with_for_update())
    await conn.execute(
        text("""SELECT p.id FROM products p JOIN supplier_offers o ON o.product_id=p.id
        WHERE o.source_id=:sid ORDER BY p.id,o.id FOR UPDATE OF p,o"""),
        dict(sid=sid),
    )
    _, _, rows, before = await state(conn, sid)
    journal = (
        await conn.scalar(
            select(operations.c.details)
            # У предыдущего шага свой журнал. Вернуть его можно только после
            # точного восстановления его конечного снимка, включая чужие привязки.
            .where(
                operations.c.action == action,
                operations.c.source_id == sid,
                operations.c.details["proof"].astext == proof,
            )
            .order_by(operations.c.id.desc())
            .limit(1)
        )
        or {}
    )
    if undo:
        if journal.get("proof") != proof or journal.get("undo") or journal.get("after") != before:
            raise Conflict("Снимок возврата устарел")
    elif before != plan["before"]:
        raise Conflict("Состояние изменилось перед записью")
    if not (plan["changes"] or plan["cards"]):
        return plan["summary"]
    await write(conn, plan, undo)
    _, _, actual, after = await state(conn, sid)
    for old, new in zip(rows, actual, strict=True):
        if any(
            old[k] != new[k]
            for k in ("key", "product_id", "id", "commercial", "relation", "version", "raw_hash")
        ):
            raise Conflict("Не подтверждена сохранность связей и цен")
    if undo and after != plan["before"]:
        raise Conflict("Не подтверждён точный возврат")
    result = dict(plan["summary"], before=before, after=after, proof=proof, undo=undo)
    await log(conn, action, "supplier_details", "succeeded", source_id=sid, details=result)
    return result


async def main():
    from app.composition.container import Container

    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("profile", choices=["gazovik", "valtec"])
    cli.add_argument("source", type=UUID)
    cli.add_argument("action", choices=["preview", "apply", "undo"])
    args = cli.parse_args()
    app = Container(Settings())
    try:
        await app.terms.pin()
        async with app.engine.begin() as conn:
            if args.action == "preview":
                await conn.execute(
                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                )
                result = await preview(conn, app, args.source, args.profile)
            else:
                plan = json.load(sys.stdin)
                if (str(args.source), args.profile) != (plan["sid"], plan["profile"]):
                    raise Conflict("Предоставлен план другого источника")
                result = await apply(conn, app, plan, undo=args.action == "undo")
        print(json.dumps(result, ensure_ascii=False, default=str))
    finally:
        await app.engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
