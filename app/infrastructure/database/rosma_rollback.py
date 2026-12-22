# app/infrastructure/database/rosma_rollback.py
"""Адресный откат переноса предложений. Прайсы, утверждённые сметы и аудит неизменяемы."""

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.application.timing import timed
from app.domain.catalog import fingerprint
from app.infrastructure.database.jobs import Conflict, log
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.rosma_matching import (
    RosmaMatches,
    _apply_checked,
    plan_rosma_matches,
)
from app.infrastructure.database.schema import operations

_PRODUCT = "product_id=ANY(CAST(:scope AS uuid[]))"
_DRAFTS = f"""
    SELECT s.id FROM procurement_sessions s
     JOIN procurement_items i ON i.session_id=s.id
     JOIN procurement_candidates c ON c.item_id=i.id
    WHERE s.status IN ('draft','previewed') AND c.{_PRODUCT}
"""
# Фиксированный список записываемых полей. План на диске не может задать SQL или имена таблиц.
_FIELDS = {
    "products": (
        "id=ANY(CAST(:scope AS uuid[])) OR (archived_at IS NOT NULL AND "
        "attributes->>'merged_into'=ANY(CAST(:aliases AS text[])))",
        "name mpn normalized_mpn manufacturer_id unit attributes archived_at updated_at",
    ),
    "supplier_offers": (_PRODUCT, "product_id characteristic_extraction"),
    "product_mappings": (_PRODUCT, "product_id revoked_at"),
    "discount_rule_scopes": (_PRODUCT, "product_id"),
    "procurement_candidates": (_PRODUCT, "product_id"),
    "procurement_sessions": (f"id IN ({_DRAFTS})", "status revision preview updated_at"),
    "procurement_allocations": (
        f"item_id IN (SELECT id FROM procurement_items WHERE session_id IN ({_DRAFTS}))",
        "calculation_snapshot",
    ),
}


async def _snapshot(conn: AsyncConnection, ids: list[str], lock: bool) -> dict[str, str]:
    """Блокирует лишь затронутые строки и сохраняет JSON PostgreSQL без потери точности."""
    data = {}
    args = {"scope": [UUID(x) for x in ids], "aliases": ids}
    for table, (where, _) in _FIELDS.items():
        sql = f"""
            SELECT coalesce(jsonb_agg(to_jsonb(r) ORDER BY r.id), '[]'::jsonb)::text
            FROM (SELECT * FROM {table} WHERE {where} ORDER BY id {"FOR UPDATE" if lock else ""}) r
        """
        data[table] = await conn.scalar(text(sql), args)
    return data


def save_plan(path: Path, payload: dict) -> None:
    """Публикует только целый план, сохраняя прежний при сбое или совпадении имён."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    stream = NamedTemporaryFile(
        "w", dir=path.parent, encoding="utf-8", suffix=".part", delete=False
    )
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump(payload, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        # Обе ссылки в одном каталоге. При коллизии link не заменяет готовый план.
        os.link(temporary, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


@timed
async def apply_with_rollback(
    conn: AsyncConnection, supplier_id: UUID, digest: str, path: Path
) -> RosmaMatches:
    """Сначала план возврата, затем перенос. Подтверждение сохраняется в одной транзакции с ним."""
    await catalog_lock(conn)
    result = await plan_rosma_matches(conn, supplier_id)
    if result.digest != digest:
        raise Conflict("Изменились участники или условия объединения РОСМА, повторите сверку")
    redirects = result.plan.redirects
    if not redirects:
        return result
    await conn.execute(text("SET LOCAL TIME ZONE 'UTC'"))
    ids = sorted(map(str, set(redirects) | set(redirects.values())))
    before = await _snapshot(conn, ids, True)
    payload = dict(
        schema=1,
        supplier=str(supplier_id),
        plan=digest,
        products=ids,
        redirects={str(old): str(new) for old, new in redirects.items()},
        before=before,
    )
    save_plan(path, payload)
    await _apply_checked(conn, result)
    after = await _snapshot(conn, ids, True)
    await log(
        conn,
        "rosma_merge_snapshot",
        "rosma-santech",
        "succeeded",
        supplier_id=supplier_id,
        details=dict(snapshot=fingerprint(payload), after=fingerprint(after)),
    )
    return result


@timed
async def undo_matches(conn: AsyncConnection, path: Path, *, apply: bool = False) -> dict:
    """Запрещает откат при новых ценах, связях, решениях 1С и изменённых черновиках."""
    await catalog_lock(conn, shared=not apply)
    await conn.execute(text("SET LOCAL TIME ZONE 'UTC'"))
    payload = json.loads(path.read_text(encoding="utf-8"))
    digest = fingerprint(payload)
    expected = await conn.scalar(
        select(operations.c.details["after"].astext)
        .where(
            operations.c.action == "rosma_merge_snapshot",
            operations.c.details["snapshot"].astext == digest,
        )
        .order_by(operations.c.id.desc())
        .limit(1)
    )
    if not expected or payload.get("schema") != 1:
        raise Conflict("Адресный план не соответствует журналу завершённого объединения")
    ids = payload["products"]
    before = payload["before"]
    current = await _snapshot(conn, ids, apply)
    info = dict(products=len(ids), redirects=len(payload["redirects"]), snapshot=digest)
    if current == before:
        return dict(info, state="already_restored")
    if fingerprint(current) != expected:
        raise Conflict("После объединения изменились строки. Нужна адресная повторная сверка")
    if not apply:
        return dict(info, state="ready")
    await restore_rows(conn, before, current)
    if await _snapshot(conn, ids, True) != before:
        raise Conflict("Проверка восстановленных адресных связей не пройдена")
    await log(
        conn,
        "rosma_merge_undo",
        "rosma-santech",
        "succeeded",
        supplier_id=UUID(payload["supplier"]),
        details=info,
    )
    return dict(info, state="restored")


async def restore_rows(conn: AsyncConnection, before: dict, current: dict) -> None:
    """Восстанавливает только разрешённые столбцы из уже сверенного журнала."""
    for table, (_, fields) in _FIELDS.items():
        if before[table] == current[table]:
            continue
        assignments = ",".join(f"{key}=r.{key}" for key in fields.split())
        await conn.execute(
            text(f"""UPDATE {table} t SET {assignments}
                FROM jsonb_populate_recordset(NULL::{table},CAST(:saved AS jsonb)) r
                WHERE t.id=r.id AND to_jsonb(t) IS DISTINCT FROM to_jsonb(r)"""),
            {"saved": before[table]},
        )
