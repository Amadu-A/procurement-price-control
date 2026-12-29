# app/infrastructure/database/identity_review.py
"""Адресная сверка независимых групп из аудита. Вход не задаёт целевые UUID или SQL."""

import argparse
import asyncio
import json
import re
from datetime import UTC, datetime
from itertools import combinations
from pathlib import Path
from uuid import UUID

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from app.application.vi_openapi import ADAPTER, INN, KPP
from app.composition.container import Container
from app.domain import catalog_characteristics_extractor as catalog
from app.domain.catalog import fingerprint, normalized
from app.domain.dreno import inlet
from app.domain.product_identity import Evidence, conflict
from app.domain.rosma_identity import rosma_code, rosma_conflict
from app.domain.rotorica import tool_model, xml_correction
from app.infrastructure.database.catalog_review import identity, write_batch
from app.infrastructure.database.characteristics import file_fields, read_sources, skip_retag
from app.infrastructure.database.enrichment_inputs import inputs
from app.infrastructure.database.jobs import Conflict, log
from app.infrastructure.database.product_identity import (
    _LOAD,
    ProductIdentityRepository,
    catalog_lock,
)
from app.infrastructure.database.rosma_rollback import _snapshot, restore_rows, save_plan
from app.infrastructure.database.rosma_run import _build, _check_revision, _exclusive, _guard, _load
from app.infrastructure.database.schema import offers, operations
from app.settings import Settings

_ACTOR = "identity-review"
_MEASURES = {"pn", "dn", "width", "depth", "length", "power"}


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


def _difference(a: Evidence, b: Evidence) -> str | None:
    if reason := conflict(a, b):
        if reason == "model" and tool_model(a.values) and tool_model(b.values):
            return "rotorica_tool"
        return reason
    code = rosma_code(a.values.get("article"))
    if code and code == rosma_code(b.values.get("article")):
        return rosma_conflict(a.values, b.values, code)
    return None


def _partition(group, item, records, plan, ids, before):
    """Сверяет именно предложенное распределение. Идентификаторы новых карточек выбирает план."""
    parts = [[UUID(x) for x in part] for part in item["partition"]]
    flat = [x for part in parts for x in part]
    if (
        item["action"] != "split"
        or len(parts) < 2
        or not all(parts)
        or len(flat) != len(ids)
        or set(flat) != ids
        or item["members"] != item["ids"]
        or len(item["ids"]) != len(ids)
    ):
        raise Conflict(f"{group} — неполный или повторяющийся состав")
    actual = {}
    for i, part in enumerate(parts):
        targets = {plan.moves.get(k, records[k]["product_id"]) for k in part}
        if len(targets) != 1 or (i == 0 and targets != before):
            raise Conflict(f"{group} — расходятся состав или исходная карточка")
        target = targets.pop()
        if target in actual or i and target not in plan.cards:
            raise Conflict(f"{group} — план не выделяет согласованные исполнения")
        actual[target] = part
    facts = {k: Evidence.from_values(_facts(records[k])) for k in ids}
    separate_media = False
    for x, y in combinations(ids, 2):
        same = any(x in part and y in part for part in parts)
        reason = _difference(facts[x], facts[y])
        allowed = _MEASURES | {
            "rosma_conflict:Длина погружной части",
            "rosma_conflict:Модель",
            "ld_medium",
            "rotorica_tool",
            "dreno_inlet",
        }
        if (same and reason) or (not same and reason not in allowed):
            raise Conflict(f"{group} — нет подтверждения распределения пары {x}, {y}")
        if reason == "ld_medium":
            separate_media = True
    if separate_media:
        for target, part in actual.items():
            if target in plan.cards and {facts[k].values.get("ld_medium") for k in part} == {"нет"}:
                # В коде изготовителя среда однозначна, но её нет в тексте заголовка.
                title = re.sub(
                    r"\bpride\s+(pride)\b", r"\1", plan.cards[target]["name"], flags=re.I
                )
                plan.cards[target]["name"] = f"{title} · для жидкости"


def _validate(selected, records, plan, scope):
    """Требует полного состава групп и независимых свидетельств для обеих сторон."""
    seen = set()
    targets = set()
    redirects = {}
    if plan.replaced:
        raise Conflict("Нельзя заменять товар при сверке")
    for group, item in selected.items():
        ids = {UUID(x) for x in item["members"]}
        before = {UUID(x) for x in item["cards"]}
        if (
            ids - seen != ids
            or len(ids) != len(item["members"])
            or not ids.issubset(records)
            or {records[i]["product_id"] for i in ids} != before
        ):
            raise Conflict(f"{group} — изменились связи предложений")
        seen.update(ids)
        after = {plan.moves.get(i, records[i]["product_id"]) for i in ids}
        if targets & after or (after & scope) - before:
            raise Conflict(f"{group} — пересечение итоговых карточек независимых групп")
        targets.update(after)
        if "partition" in item:
            _partition(group, item, records, plan, ids, before)
            continue
        if item.get("aliases") or item.get("refresh"):
            raise Conflict("Уточнение требует полного состава исполнений")
        if (
            len(item["ids"]) != 2
            or len(set(item["ids"])) != 2
            or not {UUID(i) for i in item["ids"]} <= ids
        ):
            raise Conflict(f"{group} — неполная пара")
        pair = [records[UUID(i)] for i in item["ids"]]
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
            ):
                raise Conflict(
                    f"{group} — нет подтверждения полного артикула, продавцов и исполнения"
                )
            redirects[next(iter(before - after))] = next(iter(after))
        else:
            if len(after) != 2 or not before < after or conflict(a, b) not in _MEASURES:
                raise Conflict(f"{group} — разделение не подтверждено")
            for x, y in combinations(ids, 2):
                first, second = records[x], records[y]
                if plan.moves.get(x, first["product_id"]) == plan.moves.get(
                    y, second["product_id"]
                ) and conflict(
                    Evidence.from_values(_facts(first)), Evidence.from_values(_facts(second))
                ):
                    raise Conflict(f"{group} — конфликт оставшихся соседей")
    if seen != records.keys() or not plan.moves.keys() <= seen:
        raise Conflict("Обнаружены неучтённые соседи")
    if plan.cards.keys() - scope != targets - scope or plan.redirects != redirects:
        raise Conflict("План изменяет несогласованные карточки или ссылки")


async def _observations(conn, ids):
    """Привязывает адресное решение к ценам и исходным наблюдениям каждого соседа."""
    rows = await conn.execute(
        text("""SELECT o.id,
            (SELECT md5(string_agg(md5(to_jsonb(i)::text), '' ORDER BY i.id))
               FROM price_list_items i WHERE i.offer_id=o.id),
            (SELECT md5(string_agg(md5(to_jsonb(v)::text), '' ORDER BY v.id))
               FROM offer_versions v WHERE v.offer_id=o.id)
            FROM supplier_offers o WHERE o.id=ANY(CAST(:ids AS uuid[])) ORDER BY o.id"""),
        dict(ids=list(ids)),
    )
    return fingerprint([tuple(row) for row in rows])


def _alias_matches(saved: dict, offer: dict) -> bool:
    """В одной загрузке одинаковое время создания бывает у разных предложений."""
    anchor = saved["attributes"].get("identity_anchor")
    mpn = normalized(saved.get("mpn"))
    return (
        saved["name"] == offer["original_name"]
        and saved["created_at"] == offer["created_at"]
        and (anchor is None or anchor == [offer["source_id"], offer["source_item_key"]])
        and (not mpn or mpn == normalized(offer.get("mpn_raw")))
    )


async def _amendments(conn, selected, before, plan):
    """Заново разбирает только явно выбранные исходники, без запроса модели и ручного ввода фактов."""
    cards = {r["id"]: r for r in json.loads(before["products"])}
    offers = {r["id"]: r for r in json.loads(before["supplier_offers"])}
    aliases = {}
    changes = []
    for key, item in selected.items():
        if "partition" not in item:
            continue
        for alias, ident in item.get("aliases", {}).items():
            saved = cards.get(alias)
            origin = item["cards"][0]
            if (
                not saved
                or not saved["archived_at"]
                or saved["attributes"].get("merged_into") != origin
                or ident not in item["members"]
                or UUID(ident) not in plan.moves
                or [i for i in item["members"] if _alias_matches(saved, offers[i])] != [ident]
                or alias in aliases
                or not await conn.scalar(
                    select(operations.c.id)
                    .where(
                        operations.c.action == "product_merge",
                        operations.c.result == "succeeded",
                        operations.c.details["redirects"][alias].astext == origin,
                    )
                    .limit(1)
                )
            ):
                raise Conflict(f"{key} — не подтверждён архивный адрес")
            aliases[alias] = ident
        refresh = item.get("refresh", [])
        if not refresh:
            continue
        if not set(refresh) <= set(item["members"]) or len(set(refresh)) != len(refresh):
            raise Conflict(f"{key} — неверный состав уточнений")
        ids = [UUID(i) for i in refresh]
        found = await inputs(conn, [UUID(item["cards"][0])], offer_ids=ids)
        for ident in ids:
            current = found.get(ident)
            if not current or not current["previous"]:
                raise Conflict(f"{key} — нет исходного извлечения")
            old = current["previous"]
            row = catalog.catalog_row(0, current["fields"])
            model = old.get("model")
            result = catalog.prepare(row, current, model)
            if not result or not result["facts"] or result["mode"] not in {"cached", "revalidated"}:
                raise Conflict(f"{key} — нет подтверждённого разбора прежних данных")
            value = catalog.source_record(current, result, model, None)
            changes.append(dict(**identity(current), before=old, after=value))
    return aliases, changes


async def _xml_articles(conn, selected, records, saved):
    """Проверяет собственное наблюдение ВИ. Входной план не задаёт новый артикул."""
    articles = {}
    for item in selected.values():
        for member in item.get("correct_xml", []):
            ident = UUID(member)
            if (
                "partition" not in item
                or member not in item["members"]
                or ident not in records
                or member in articles
                or saved[member]["characteristic_extraction"]
            ):
                raise Conflict("Не подтверждён состав адресного уточнения XML")
            row = records[ident]
            xml = await conn.scalar(
                text("""SELECT i.original_payload FROM price_list_items i
                    JOIN supplier_offers o ON o.id=i.offer_id AND i.source_id=o.source_id
                    JOIN supplier_sources ss ON ss.id=o.source_id AND ss.supplier_id=o.supplier_id
                    JOIN suppliers s ON s.id=ss.supplier_id
                    WHERE i.offer_id=:offer AND i.is_primary AND i.id>=o.identity_from_item
                      AND i.price_list_id IS NOT NULL AND ss.adapter=:adapter
                      AND s.inn=:inn AND s.kpp=:kpp ORDER BY i.id DESC LIMIT 1"""),
                dict(offer=ident, adapter=ADAPTER, inn=INN, kpp=KPP),
            )
            article = xml_correction(xml or {})
            if (
                not article
                or xml["sku"] != row["source_item_key"]
                or xml["sku"] != saved[member]["sku"]
                or xml["name"] != row["original_name"]
                or xml["vendorCode"] != row["supplier_article"]
                or xml["vendor"] != row["original_brand"]
                or row["mpn_raw"]
                or not tool_model(dict(_facts(row), article=article))
            ):
                raise Conflict("Нет согласованного доказательства артикула ВИ")
            articles[member] = article
            row["supplier_article"] = article
    return articles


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
    articles = await _xml_articles(conn, selected, records, offers)
    values = {k: _facts(r) for k, r in records.items()}
    plan, cards = await ProductIdentityRepository(conn.engine, 500).plan(
        conn, product_ids=scope, preview_identity=values
    )
    _validate(selected, records, plan, scope)
    inlets = {k: v["article"] for k, v in values.items() if inlet(v)}
    if inlets:
        # Подтверждение входа по наблюдениям каждого предложения, включая исходный UUID.
        sources = await read_sources(conn, {"ids": list(scope), "fields": file_fields()})
        confirmed = {
            entry["offer_id"]: entry["raw"]["variant_source"].get("article")
            for group in sources.values()
            for entry in group
            if entry["raw"].get("variant_source")
        }
        if not inlets.items() <= confirmed.items():
            raise Conflict("Не подтверждён артикул входного фланца DRENO в исходной книге")
    if any(UUID(member) not in plan.moves for member in articles):
        raise Conflict("Уточнение разрешено только для отделяемого предложения")
    aliases, changes = await _amendments(conn, selected, before, plan)
    proof = dict(
        articles=articles,
        observations=await _observations(conn, records),
        amendments=fingerprint(changes),
        rows=fingerprint(sorted(values.items())),
        source=fingerprint(before),
        groups=fingerprint(selected),
        moves=sorted([str(k), str(v) if v in scope else "split"] for k, v in plan.moves.items()),
        redirects={str(k): str(v) for k, v in plan.redirects.items()},
    )
    return scope, before, records, plan, cards, proof, aliases, changes


async def review(conn: AsyncConnection, folder: Path, *, apply: bool = False) -> dict:
    """Обязательная повторная сверка плана и всех версий под блокировкой перед записью."""
    await conn.execute(text("SET LOCAL TIME ZONE 'UTC'"))
    selected = _load(folder / "approved.json")
    if apply:
        await catalog_lock(conn)
        await _check_revision(conn)
        if await conn.scalar(
            text(
                "SELECT EXISTS(SELECT 1 FROM processing_jobs WHERE status IN ('queued','running'))"
            )
        ):
            raise Conflict("Идёт обработка каталога")
    scope, before, records, plan, cards, proof, aliases, changes = await _calculate(
        conn, selected, apply
    )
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
            aliases=aliases,
            facts={row["offer_id"]: row["after"]["facts"] for row in changes},
            stamp=fingerprint(stamp),
        )
    if not path.exists() or _load(path) != stamp:
        raise Conflict("Сначала выполните preview. Данные и версия должны совпадать")
    created = plan.cards.keys() - scope
    scope_all = scope | created
    result = dict(
        stamp=fingerprint(stamp),
        groups=len(selected),
        moves=len(plan.moves),
        redirects=len(plan.redirects),
        created=len(created),
        refreshed=len(changes),
        aliases=len(aliases),
    )
    payload = dict(
        schema=1,
        stamp=stamp,
        before=before,
        aliases=aliases,
        changes=changes,
        scope=sorted(map(str, scope)),
        created=sorted(map(str, created)),
        moves={str(k): [str(records[k]["product_id"]), str(v)] for k, v in plan.moves.items()},
    )
    for row in changes:
        row["after"]["extracted_at"] = datetime.now(UTC).isoformat()
    journal = folder / f"return-{fingerprint(payload)}.json"
    save_plan(journal, payload)
    if changes:
        await write_batch(conn, changes)
    for member, article in proof["articles"].items():
        await conn.execute(
            update(offers).where(offers.c.id == UUID(member)).values(supplier_article=article)
        )
    prices = await _guard(conn, scope, [])
    repo = ProductIdentityRepository(conn.engine, 500)
    with skip_retag():
        await repo.apply(conn, plan, cards, _ACTOR)
    for alias, ident in aliases.items():
        await conn.execute(
            text("""UPDATE products SET attributes=attributes ||
                 jsonb_build_object('merged_into',CAST(:target AS text)),updated_at=now()
                 WHERE id=:alias AND archived_at IS NOT NULL"""),
            dict(target=str(plan.moves[UUID(ident)]), alias=UUID(alias)),
        )
    after = await _snapshot(conn, sorted(map(str, scope_all)), True)
    for row in json.loads(after["supplier_offers"]):
        article = proof["articles"].get(row["id"])
        if article and article != row["supplier_article"]:
            raise Conflict("Не подтверждён итоговый артикул поставщика")
    if prices != await _guard(conn, scope_all, []) or proof["observations"] != await _observations(
        conn, records
    ):
        raise Conflict("Изменились версии цен или извлечения")
    expected = {str(k): str(plan.moves.get(k, v["product_id"])) for k, v in records.items()}
    if {r["id"]: r["product_id"] for r in json.loads(after["supplier_offers"])} != expected:
        raise Conflict("Итоговые связи не соответствуют плану")
    redirects = proof["redirects"].copy()
    for row in json.loads(before["products"]):
        if row["archived_at"]:
            old = row["attributes"].get("merged_into")
            redirects[row["id"]] = redirects.get(old, old)
    redirects.update({alias: expected[ident] for alias, ident in aliases.items()})
    saved = {
        r["id"]: r["attributes"].get("merged_into")
        for r in json.loads(after["products"])
        if r["archived_at"]
    }
    if saved != redirects:
        raise Conflict("Не подтверждён архивный адрес")
    repeated, _ = await repo.plan(
        conn,
        product_ids=scope_all - plan.redirects.keys(),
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
    observations = data["stamp"]["proof"].get("observations")
    members = [UUID(r["id"]) for r in json.loads(current["supplier_offers"])]
    if observations and observations != await _observations(conn, members):
        raise Conflict("После записи изменились наблюдения или история цен")
    await restore_rows(conn, data["before"], current)
    for offered in json.loads(data["before"]["supplier_offers"]):
        if offered["id"] in data["stamp"]["proof"].get("articles", {}):
            await conn.execute(
                update(offers)
                .where(offers.c.id == UUID(offered["id"]))
                .values(supplier_article=offered["supplier_article"])
            )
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
