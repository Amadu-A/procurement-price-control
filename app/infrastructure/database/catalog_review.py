# app/infrastructure/database/catalog_review.py
"""План повторной проверки предложений. Пакеты адресуются по хешу и номеру."""

import gzip
import hashlib
import json
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from sqlalchemy import text

from app.domain import catalog_characteristics_extractor as catalog
from app.domain.catalog_characteristics import triplet
from app.domain.characteristics import dictionary
from app.infrastructure.database.active_offers import active_offer_sql
from app.infrastructure.database.characteristics import refresh_products, skip_retag
from app.infrastructure.database.enrichment_inputs import (
    OBSERVATIONS,
    OFFER_TABLES,
    PROJECTION,
    VLM_ALLOWED,
    build_item,
    input_columns,
    inputs,
)
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.product_identity import catalog_lock


def _save(path, value):
    data = json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":")).encode()
    if path.suffix == ".gz":
        data = gzip.compress(data, compresslevel=1, mtime=0)
    with path.open("xb") as f:
        f.write(data)
    return hashlib.sha256(data).hexdigest()


def verified(path, digest):
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise Conflict("Не совпадает контрольная сумма плана")
    return json.loads(gzip.decompress(data) if path.suffix == ".gz" else data)


async def snapshot(engine, path: Path, supplier=None):
    """Единый снимок без ожидания модели и без изменения рабочих данных."""
    async with engine.connect() as conn:
        await conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        stream = await conn.stream(
            text(f"""SELECT {PROJECTION},o.sku
           FROM {OFFER_TABLES} JOIN products p ON p.id=o.product_id {OBSERVATIONS}
           WHERE {active_offer_sql()} AND {VLM_ALLOWED}
           AND (CAST(:supplier AS uuid) IS NULL OR o.supplier_id=:supplier)
           ORDER BY o.id"""),
            dict(fields=input_columns(), supplier=supplier),
        )
        with gzip.open(path, "xt", encoding="utf-8", compresslevel=1) as output:
            async for row in stream.mappings():
                output.write(json.dumps(dict(row), ensure_ascii=False, default=str) + "\n")


def identity(item):
    return {
        k: str(item[k])
        for k in (
            "offer_id",
            "product_id",
            "supplier_id",
            "source_id",
            "version_id",
            "observation_id",
            "api_id",
            "hash",
        )
    }


def _properties(facts):
    return {
        (triplet(f), f.get("usage") == ["search"], f.get("role"), f.get("owner")) for f in facts
    }


def decide(item, model, cache, stamp):
    """Прямые поля уже обслуживаются compose. Не размножаем их по миллиону JSON."""
    old = item["previous"]
    row = catalog.catalog_row(0, item["fields"])
    if catalog.current(item):
        return "current", old
    if (
        cache is not None
        and cache.get("hash") == catalog.cache_key(row)
        and cache.get("model", model) == model
    ):
        answer = cache["proposals"]
        if (
            not isinstance(answer, list)
            or len(answer) > 80
            or not all(catalog.valid_proposal(f) for f in answer)
        ):
            raise Conflict("Испорчены поля кеша")
        result = catalog.validate(row, item, answer, model)
    else:
        result = catalog.prepare(row, item, model)
    if result is None:
        return "pending", old
    mode = result["mode"]
    if not old and mode in ("direct", "no_input"):
        return mode, None
    if (
        mode == "revalidated"
        and _properties(result["facts"]) == _properties(old["facts"])
        and not old.get("incomplete")
        and not old.get("stale")
    ):
        return mode, old
    return mode, catalog.source_record(item, result, model, stamp)


def preview(rows, folder: Path, model: str, cache=None, batch=150, report=None):
    """Фиксирует решение для каждого offer_id, включая пустые и неизменившиеся."""
    if not 1 <= batch <= 500:
        raise ValueError("Размер пакета от 1 до 500")
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    stamp = datetime.now(UTC).isoformat()
    stats = defaultdict(Counter)
    changes = []
    missing = {}
    pieces = []
    seen = set()
    with gzip.open(folder / "audit.jsonl.gz", "xt", encoding="utf-8", compresslevel=1) as log:
        for row in rows:
            item = build_item(row)
            oid = str(item["offer_id"])
            if oid in seen:
                raise Conflict("Повтор предложения в снимке")
            seen.add(oid)
            prev = item["previous"]
            mode, result = decide(item, model, (cache or {}).get(oid), stamp)
            if mode == "pending":
                missing[oid] = item["fields"]
            changed = prev != result
            n = len(item["fields"]["structured"])
            a = len((prev or {}).get("facts", ()))
            b = len((result or {}).get("facts", ()))
            stats[str(item["source_id"])].update(
                checked=1,
                columns=int(n > 0),
                direct_count=n,
                empty_before=int(a + n == 0),
                empty_after=int(b + n == 0),
                text_before=a,
                text_after=b,
                with_text=int(b > 0),
                changed=int(changed),
                **{mode: 1},
            )
            log.write(
                json.dumps(
                    [
                        oid,
                        str(item["product_id"]),
                        str(item["source_id"]),
                        item["hash"],
                        mode,
                        n,
                        a,
                        b,
                        changed,
                    ]
                )
                + "\n"
            )
            if changed:
                changes.append(dict(**identity(item), before=prev, after=result))
                if len(changes) == batch:
                    pieces.append(_save(folder / f"{len(pieces):06}.json.gz", changes))
                    changes = []
            if report:
                report(row, item, mode, result)
    if changes:
        pieces.append(_save(folder / f"{len(pieces):06}.json.gz", changes))
    todo = _save(folder / "pending.json.gz", missing)
    meta = dict(
        parts=pieces,
        created_at=stamp,
        reviewed=len(seen),
        pending=len(missing),
        pending_sha=todo,
        model=model,
        revision=dictionary().revision,
        validation=catalog.VALIDATION_VERSION,
        stats=stats,
    )
    sha = _save(folder / "manifest.json", meta)
    return dict(
        sha256=sha,
        parts=len(pieces),
        reviewed=len(seen),
        pending=len(missing),
        changed=sum(x["changed"] for x in stats.values()),
    )


async def write_batch(conn, part, undo=False):
    """Блокируем только применение одного пакета. Сравниваем и версию, и старое извлечение."""
    await catalog_lock(conn)
    ids = [UUID(x["offer_id"]) for x in part]
    if not ids or len(ids) != len(set(ids)):
        raise Conflict("Неверный состав пакета")
    await conn.execute(
        text(
            "SELECT id FROM supplier_offers WHERE id=ANY(CAST(:ids AS uuid[])) ORDER BY id FOR UPDATE"
        ),
        dict(ids=ids),
    )
    found = await inputs(conn, [UUID(x["product_id"]) for x in part], offer_ids=ids)
    before, after = ("after", "before") if undo else ("before", "after")
    changes = []
    affected = set()
    for ident, row in zip(ids, part, strict=True):
        item = found.get(ident)
        if not item or any(row[k] != v for k, v in identity(item).items()):
            raise Conflict(f"Изменилась редакция предложения {ident}")
        if item["previous"] == row[after]:
            continue
        if item["previous"] != row[before]:
            raise Conflict(f"Изменились характеристики предложения {ident}")
        changes.append(dict(id=str(ident), value=row[after]))
        affected.add(item["product_id"])
    if changes:
        await conn.execute(
            text("""UPDATE supplier_offers o SET characteristic_extraction=q.value
           FROM jsonb_to_recordset(CAST(:changes AS jsonb)) q(id uuid,value jsonb) WHERE o.id=q.id"""),
            dict(changes=json.dumps(changes, ensure_ascii=False)),
        )
        with skip_retag():
            await refresh_products(conn, sorted(affected))
    return Counter(checked=len(ids), updated=len(changes), unchanged=len(ids) - len(changes))


async def apply(
    engine, folder: Path, digest: str, *, undo=False, first=0, last=None, on_progress=None
):
    manifest = verified(folder / "manifest.json", digest)
    if (
        manifest["revision"] != dictionary().revision
        or manifest["validation"] != catalog.VALIDATION_VERSION
    ):
        raise Conflict("Изменилась версия словаря или правил")
    hashes = manifest["parts"]
    if last is None:
        last = len(hashes)
    if not 0 <= first <= last <= len(hashes):
        raise ValueError("Номер пакета вне плана")
    stats = Counter()
    for i in range(first, last):
        part = verified(folder / f"{i:06}.json.gz", hashes[i])
        async with engine.begin() as conn:
            delta = await write_batch(conn, part, undo)
        stats.update(delta)
        if on_progress:
            on_progress(dict(batch=i, **stats))
    return dict(stats)


def configure(modes):
    cmd = modes.add_parser("catalog-review", help="Проверка предложений и версионный откат")
    cmd.add_argument("action", choices=("snapshot", "preview", "resolve", "apply", "undo"))
    cmd.add_argument("folder", type=Path)
    cmd.add_argument("--supplier", type=UUID)
    cmd.add_argument("--sha256")
    cmd.add_argument("--input", type=Path)
    cmd.add_argument("--job-id", type=UUID, action="append")
    cmd.add_argument("--first", type=int, default=0)
    cmd.add_argument("--last", type=int)


async def execute(container, args, output):
    folder = args.folder
    if args.action == "snapshot":
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        path = folder / "snapshot.jsonl.gz"
        await snapshot(container.engine, path, args.supplier)
        return dict(snapshot=path)
    if args.action == "preview":
        cache = {}
        for jid in args.job_id or []:
            cache.update(await container.enrichment_jobs.review_answers(jid))
        if not args.input:
            raise ValueError("Укажите файл снимка --input")
        with gzip.open(args.input, "rb") as lines:
            return preview(map(json.loads, lines), folder, container.settings.spec_vlm_model, cache)
    if not args.sha256:
        raise ValueError("Укажите sha256 проверенного плана")
    if args.action == "resolve":
        plan = verified(folder / "manifest.json", args.sha256)
        pending = verified(folder / "pending.json.gz", plan["pending_sha"])
        return await container.enrichment_jobs.review(pending)
    return await apply(
        container.engine,
        folder,
        args.sha256,
        undo=args.action == "undo",
        first=args.first,
        last=args.last,
        on_progress=output,
    )
