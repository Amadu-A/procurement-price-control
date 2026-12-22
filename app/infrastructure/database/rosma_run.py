# app/infrastructure/database/rosma_run.py
"""Разовый адресный проход после приёмки. Не подключается к запуску приложения и worker."""

import argparse
import asyncio
import csv
import hashlib
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.composition.container import Container
from app.domain.catalog import fingerprint
from app.domain.characteristics import dictionary
from app.infrastructure.database.characteristics import refresh_products, skip_retag
from app.infrastructure.database.jobs import Conflict, log
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.rosma_matching import RosmaMatches, plan_rosma_matches
from app.infrastructure.database.rosma_reparse import _save, rosma_reparse, rosma_rollback
from app.infrastructure.database.rosma_rollback import apply_with_rollback, undo_matches
from app.infrastructure.database.schema import offers, operations
from app.settings import Settings

_ROOT = Path(__file__).resolve().parents[2]
_BUILD = _ROOT.parent / "BUILD_SHA"
_STAGES = ("preview", "apply", "undo")


def code_hash() -> str:
    """Одинаковая сумма всех Python-модулей app в checkout Windows и в образе Linux."""
    digest = hashlib.sha256()
    for path in sorted(_ROOT.rglob("*.py"), key=lambda p: p.relative_to(_ROOT).as_posix()):
        digest.update(
            path.relative_to(_ROOT).as_posix().encode()
            + b"\0"
            + path.read_bytes().replace(b"\r\n", b"\n")
            + b"\0"
        )
    return digest.hexdigest()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@contextmanager
def _exclusive(directory: Path) -> Iterator[None]:
    """Блокировка ядра снимается и при аварийном завершении процесса."""
    with (directory / "rosma.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise Conflict("Не удалось получить исключительную блокировку прохода") from exc
        yield


def _build() -> dict:
    sha = os.environ.get("PPC_RUN_SHA", "")
    if not re.fullmatch("[0-9a-f]{40}", sha) or _BUILD.read_text().strip() != sha:
        raise Conflict("Не совпадают BUILD_SHA и PPC_RUN_SHA")
    return dict(sha=sha, code=code_hash(), dictionary=[dictionary().version, dictionary().revision])


async def _check_revision(conn: AsyncConnection) -> None:
    rev = await conn.scalar(text("SELECT revision FROM characteristic_registry FOR SHARE"))
    if rev != dictionary().revision:
        raise Conflict("За время прохода изменился справочник")


async def _guard(conn: AsyncConnection, products: set[UUID], changed: list[UUID]) -> dict:
    """Сверяет цены и независимые извлечения всех соседей затронутых карточек."""
    rows = await conn.execute(
        text("""
        SELECT o.id, o.current_version_id, md5(to_jsonb(v)::text),
          CASE WHEN NOT (o.id=ANY(CAST(:changed AS uuid[])))
               THEN md5(o.characteristic_extraction::text) END
        FROM supplier_offers o LEFT JOIN offer_versions v ON v.id=o.current_version_id AND v.offer_id=o.id
        WHERE o.product_id=ANY(CAST(:products AS uuid[]))
    """),
        dict(products=list(products), changed=changed),
    )
    return {oid: (version, digest, preserved) for oid, version, digest, preserved in rows}


def _reports(directory: Path, result: RosmaMatches) -> None:
    for name, rows in (("rosma_matches", result.rows), ("conflicts", result.conflicts)):
        columns = (
            list(rows[0])
            if rows
            else [
                "offer_id",
                "article",
                "product_id",
                "candidate_id",
                "candidate_product_id",
                "supplier",
                "old_link",
                "reason",
                "name",
                "candidate_name",
                "candidate_article",
                "candidate_mpn",
            ]
        )
        with (directory / f"{name}.csv").open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=columns)
            writer.writeheader()
            writer.writerows(rows)


def _assert_matches(preview: RosmaMatches, actual: RosmaMatches) -> None:
    if (
        preview.rows != actual.rows
        or preview.conflicts != actual.conflicts
        or preview.plan.moves != actual.plan.moves
        or preview.plan.redirects != actual.plan.redirects
        or actual.summary["status"]["lost"]
        or sum(actual.summary["status"].values()) != len(actual.rows)
        or actual.plan.replaced
        or set(actual.plan.redirects) & set(actual.plan.redirects.values())
    ):
        raise Conflict("Не подтверждён предварительный план объединения РОСМА")


async def _verify_matches(conn: AsyncConnection, supplier: UUID, applied: RosmaMatches) -> None:
    final = await plan_rosma_matches(conn, supplier)

    def links(result, suffix):
        return {
            r["offer_id"]: (r["version_id"], r["product_id_" + suffix], r["suppliers_" + suffix])
            for r in result.rows
        }

    if final.plan.moves or links(final, "before") != links(applied, "after"):
        raise Conflict("Повторное сопоставление РОСМА не подтвердило итоговые группы")


async def _merge(c: Container, directory: Path, *, apply: bool) -> dict:
    build = _build()
    checkpoint = directory / "rosma_release.json"
    async with c.engine.begin() as conn:
        if apply:
            await catalog_lock(conn)
            await _check_revision(conn)
            if await conn.scalar(
                text(
                    "SELECT EXISTS(SELECT 1 FROM processing_jobs WHERE status IN ('queued','running'))"
                )
            ):
                raise Conflict("Есть незавершённые задания. Повторите после окончания обработки")
        await conn.execute(text("SET LOCAL TIME ZONE 'UTC'"))
        proposed = await rosma_reparse(conn, c.settings, directory)
        supplier = await conn.scalar(
            select(offers.c.supplier_id).where(offers.c.id == next(iter(proposed)))
        )
        preview = await plan_rosma_matches(conn, supplier, preview=proposed)
        if set(proposed) != {UUID(row["offer_id"]) for row in preview.rows}:
            raise Conflict("Неполный предварительный расчёт РОСМА")
        _assert_matches(preview, preview)
        protocol = dict(**build, digest=preview.digest, book=_load(directory / "rosma_book.json"))
        if not apply:
            _reports(directory, preview)
            _save(checkpoint, protocol)
            _save(directory / "merge_preview.json", preview.summary)
            return preview.summary
        if not checkpoint.exists() or _load(checkpoint) != protocol:
            raise Conflict("Изменились версия, книга или план. Сначала повторите preview")
        cards = {UUID(r["product_id_before"]) for r in preview.rows}
        joint = set(preview.plan.redirects) | set(preview.plan.redirects.values())
        baseline = await _guard(conn, cards | joint, [])
        await rosma_reparse(conn, c.settings, directory, apply=True)
        actual = await plan_rosma_matches(conn, supplier)
        _assert_matches(preview, actual)
        # Отдельный адресный снимок при повторе после аварии до COMMIT.
        number = len(list(directory.glob("links-*.json"))) + 1
        path = directory / f"links-{number:04}.json"
        applied = await apply_with_rollback(conn, supplier, actual.digest, path)
        # Сводка объединённых карточек уже собрана в ProductIdentityRepository.transfer.
        await refresh_products(conn, cards - joint)
        await _verify_matches(conn, supplier, applied)
        if baseline != await _guard(conn, cards | joint, []):
            raise Conflict("При объединении изменились версии цен или извлечения")
        _reports(directory, applied)
        result = dict(
            **applied.summary,
            finished_at=_now(),
            links=path.name if joint else None,
            run=fingerprint(_load(directory / "rosma_release.json")),
        )
        await log(conn, "rosma_rollout", "rosma", "succeeded", details=result)
    _save(directory / "merge.json", result)
    return result


async def _merged(conn: AsyncConnection, directory: Path) -> dict | None:
    """Состояние берётся из той же транзакции, что перенос, даже после аварии до записи отчёта."""
    start = directory / "rosma_release.json"
    if not start.exists():
        return None
    latest = await conn.scalar(
        select(operations.c.details)
        .where(
            operations.c.action.in_(("rosma_rollout", "rosma_rollout_undo")),
            operations.c.details["run"].astext == fingerprint(_load(start)),
        )
        .order_by(operations.c.id.desc())
        .limit(1)
    )
    return latest if latest and not latest.get("restored") else None


async def _undo_merge(c: Container, directory: Path) -> dict:
    async with c.engine.begin() as conn:
        await catalog_lock(conn)
        current = await _merged(conn, directory)
        if not current:
            return dict(restored=False, state="no_active_merge")
        info = {}
        if current["links"]:
            info = await undo_matches(conn, directory / current["links"], apply=True)
            if info["redirects"] != current["redirects"]:
                raise Conflict("План объединения не совпадает с журналом")
        cards = await rosma_rollback(conn, directory)
        await refresh_products(conn, cards)
        result = dict(
            restored=True, run=current["run"], links=info, cards=len(cards), finished_at=_now()
        )
        await log(conn, "rosma_rollout_undo", "rosma", "succeeded", details=result)
    _save(directory / "undo-merge.json", result)
    return result


async def run(c: Container, action: str, directory: Path) -> dict:
    """Один явно выбранный шаг. Для возврата нет зависимости от актуальности допуска."""
    if action not in _STAGES:
        raise ValueError("Неизвестный шаг")
    with _exclusive(directory), skip_retag():
        if action == "undo":
            return await _undo_merge(c, directory)
        async with c.engine.connect() as conn:
            merged = await _merged(conn, directory)
        if merged:
            _save(directory / "merge.json", merged)
            return dict(merged, already_applied=True)
        return await _merge(c, directory, apply=action == "apply")


async def _execute(action: str, directory: Path) -> None:
    c = Container(Settings())
    try:
        await c.terms.pin()
        result = await run(c, action, directory)
        async with c.engine.connect() as conn:
            remaining = await conn.scalar(text("SELECT count(*) FROM product_index_changes"))
        print(json.dumps(dict(result, index_pending=remaining), ensure_ascii=False), flush=True)
    finally:
        await c.engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=_STAGES)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    asyncio.run(_execute(args.action, args.directory))
