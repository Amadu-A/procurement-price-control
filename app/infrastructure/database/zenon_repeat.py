# app/infrastructure/database/zenon_repeat.py
"""Адресный перерасчёт Зенона. План и откат не изменяют ценовую публикацию."""

import hashlib
import json
from collections import Counter
from datetime import UTC, datetime
from itertools import batched
from pathlib import Path
from uuid import UUID

from sqlalchemy import text

from app.domain.catalog_characteristics_extractor import PROMPT_VERSION, VALIDATION_VERSION
from app.domain.catalog_enrichment import input_hash, model_row
from app.domain.characteristics import dictionary
from app.domain.zenon_facts import PROFILE_VERSION, zenon_facts
from app.infrastructure.database.active_offers import active_offer_sql
from app.infrastructure.database.characteristics import refresh_products, skip_retag
from app.infrastructure.database.enrichment_inputs import OFFER_TABLES, inputs
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.rosma_rollback import save_plan

BATCH = 200


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


async def _scope(conn, source: UUID) -> list:
    rows = (
        await conn.execute(
            text(f"""
        SELECT o.id,o.sku,o.product_id,v.id price_id,v.sha256
        FROM {OFFER_TABLES}
        JOIN products p ON p.id=o.product_id
        JOIN price_lists v ON v.source_id=o.source_id AND v.is_current
        WHERE src.config->>'parser'='zenon_xlsx' AND {active_offer_sql()} AND o.source_id=:sid
        ORDER BY o.id"""),
            dict(sid=source),
        )
    ).all()
    if not rows or len(set(r.sku for r in rows)) != len(rows):
        raise Conflict("Не определена действующая серия Зенона или повторяются коды")
    return rows


def _target(item: dict, answer: dict | None, model: str, when: str) -> dict:
    old = item["previous"] or {}
    fields = item["fields"]
    if answer is not None:
        row = answer["request"]
        proposals = answer["proposals"]
        if (
            row != model_row(row["row_id"], fields)
            or not isinstance(proposals, list)
            or len(proposals) > 80
        ):
            raise Conflict("Контрольный ответ получен по другому входу или повреждён")
    else:
        if (
            old.get("stale")
            or old.get("incomplete")
            or not old.get("facts")
            or old["offer_id"] != str(item["offer_id"])
            or any(
                v != old.get("input", {}).get(k) for k, v in fields.items() if k != "catalog_name"
            )
        ):
            raise Conflict("Нужен новый ответ модели для отсутствующего или изменённого входа")
        row, proposals = model_row(0, fields), []
    facts, issues = zenon_facts(row, proposals, item)
    if any(x.get("category") == "structure" for x in issues):
        raise Conflict("Повреждён ответ модели. Повторите пакет")
    result = dict(
        hash=item["hash"],
        offer_id=str(item["offer_id"]),
        source_id=str(item["source_id"]),
        supplier_id=str(item["supplier_id"]),
        dictionary_version=dictionary().version,
        dictionary_revision=dictionary().revision,
        zenon_version=PROFILE_VERSION,
        prompt_version=PROMPT_VERSION,
        validation_version=VALIDATION_VERSION,
        model=model if answer else old.get("model"),
        input=fields,
        extracted_at=when,
        evidence_mode="fresh" if answer else "revalidated",
        facts=facts,
        issues=issues,
        incomplete=False,
    )
    if (
        old.get("hash") == result["hash"]
        and old.get("facts") == facts
        and not old.get("stale")
        and not old.get("incomplete")
    ):
        return old
    return result


def _matches(row, item, sku):
    # Для отката старого плана допустим именно прежний хеш того же входа.
    current = _identity(item, sku)
    fields = {k: v for k, v in item["fields"].items() if k != "catalog_name"}
    return all(row[k] == v for k, v in current.items() if k != "hash") and row["hash"] in (
        current["hash"],
        input_hash(dict(fields, zenon_version=PROFILE_VERSION)),
    )


def _identity(item: dict, sku: str) -> dict:
    return dict(
        id=str(item["offer_id"]),
        sku=sku,
        product=str(item["product_id"]),
        version=str(item["version_id"]),
        observation=str(item["observation_id"]),
        hash=item["hash"],
    )


async def prepare(engine, source: UUID, folder: Path, answers: dict, model: str) -> dict:
    """Снимок входов и обоих состояний. На диск попадают только закрытые файлы оператора."""
    when = datetime.now(UTC).isoformat()
    manifest = dict(
        source=str(source),
        revision=dictionary().revision,
        profile=PROFILE_VERSION,
        created_at=when,
        parts=[],
        stats=Counter(),
    )
    async with engine.connect() as conn:
        await conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        rows = await _scope(conn, source)
        manifest.update(price=str(rows[0].price_id), book=rows[0].sha256)
        if answers.keys() - {r.sku for r in rows}:
            raise Conflict("Ответы вне действующей серии")
        for number, group in enumerate(batched(rows, BATCH)):
            data = await inputs(
                conn, [r.product_id for r in group], offer_ids=[r.id for r in group]
            )
            part = []
            for row in group:
                if row.id not in data:
                    raise Conflict("Отсутствует активное предложение")
                item = data[row.id]
                after = _target(item, answers.get(row.sku), model, when)
                part.append(dict(**_identity(item, row.sku), before=item["previous"], after=after))
                stats = manifest["stats"]
                stats["offers"] += 1
                stats["empty"] += int(not after["facts"])
                stats["facts"] += len(after["facts"])
                stats["changed"] += int(item["previous"] != after)
                stats["fresh"] += int(row.sku in answers)
            path = folder / f"{number:05}.json"
            save_plan(path, part)
            manifest["parts"].append(_digest(path))
    save_plan(folder / "manifest.json", manifest)
    return dict(
        **manifest["stats"], book=manifest["book"], sha256=_digest(folder / "manifest.json")
    )


def _verified(path: Path, digest: str):
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise Conflict("Изменилась контрольная сумма плана")
    return json.loads(data)


async def _write(conn, source, plan, part, undo: bool) -> Counter:
    await catalog_lock(conn)
    price = await conn.scalar(
        text("SELECT id FROM price_lists WHERE source_id=:sid AND is_current FOR SHARE"),
        dict(sid=source),
    )
    revision = await conn.scalar(text("SELECT revision FROM characteristic_registry FOR SHARE"))
    if (
        str(price) != plan["price"]
        or revision != plan["revision"]
        or revision != dictionary().revision
    ):
        raise Conflict("Сменился прайс или справочник. Нужен новый план")
    ids = [UUID(x["id"]) for x in part]
    skus = dict(
        (
            await conn.execute(
                text(
                    "SELECT id,sku FROM supplier_offers WHERE source_id=:sid AND id=ANY(CAST(:ids AS uuid[])) ORDER BY id FOR UPDATE"
                ),
                dict(sid=source, ids=ids),
            )
        )
        .tuples()
        .all()
    )
    live = await inputs(conn, [UUID(x["product"]) for x in part], offer_ids=ids)
    before, after = ("after", "before") if undo else ("before", "after")
    changes = []
    touched = set()
    for ident, row in zip(ids, part, strict=True):
        item = live.get(ident)
        if not item or ident not in skus or not _matches(row, item, skus[ident]):
            raise Conflict("Изменился исходный товар. Нужен новый план")
        if item["previous"] == row[after]:
            continue
        if item["previous"] != row[before]:
            raise Conflict("Извлечение изменено после формирования плана")
        changes.append(dict(id=row["id"], value=row[after]))
        touched.add(item["product_id"])
    if changes:
        await conn.execute(
            text("""UPDATE supplier_offers o SET characteristic_extraction=q.value
            FROM jsonb_to_recordset(CAST(:changes AS jsonb)) q(id uuid,value jsonb) WHERE o.id=q.id"""),
            dict(changes=json.dumps(changes, ensure_ascii=False)),
        )
        with skip_retag():
            await refresh_products(conn, sorted(touched))
    return Counter(checked=len(part), updated=len(changes), unchanged=len(part) - len(changes))


async def apply(
    engine, source: UUID, folder: Path, digest: str, *, undo=False, progress=None
) -> dict:
    """Повтор подтверждённого плана пропускает уже записанные предложения, в том числе при откате."""
    plan = _verified(folder / "manifest.json", digest)
    if plan["source"] != str(source) or plan["profile"] != PROFILE_VERSION:
        raise Conflict("План другой серии или версии профиля")
    paths = [(folder / f"{n:05}.json", sha) for n, sha in enumerate(plan["parts"])]
    async with engine.connect() as conn:
        scope = await _scope(conn, source)
        live = {(str(x.id), x.sku) for x in scope}
        planned = [(x["id"], x["sku"]) for p, h in paths for x in _verified(p, h)]
        if len(planned) != len(live) or set(planned) != live:
            raise Conflict("Изменился состав серии")
    stats = Counter()
    for path, sha in paths:
        async with engine.begin() as conn:
            delta = await _write(conn, source, plan, _verified(path, sha), undo)
        stats.update(delta)
        if progress:
            progress(dict(stats))
    return dict(stats)
