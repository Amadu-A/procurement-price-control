# app/infrastructure/database/santech_repeat.py
"""Повтор Сантехкомплекта по каждому действующему предложению без сброса других продавцов."""

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.application.timing import timed
from app.domain.catalog import fingerprint
from app.domain.catalog_characteristics import raw_parameters
from app.domain.catalog_enrichment import input_hash
from app.domain.characteristics import dictionary, key
from app.domain.santech_facts import SUPPLIER_PROMPT_VERSION, SUPPLIER_VALIDATION_VERSION
from app.infrastructure.database.active_offers import active_offer_sql
from app.infrastructure.database.enrichment_inputs import OFFER_TABLES
from app.infrastructure.database.jobs import Conflict, log
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.rosma_rollback import save_plan
from app.infrastructure.database.schema import operations

_IDS = ("offer_id", "source_id", "supplier_id")
_SCOPE = "s.slug='santech' AND src.adapter='santech'"
# Краткоживущие метки версий PostgreSQL. Не участвуют в кеше, плане отката или хеше входа.
_OFFER_STAMP = "ROW(o.xmin,o.ctid,src.revision)::text"
_ITEM_STAMP = "ROW(i.id,i.xmin,i.ctid)::text"
_LATEST = """
    FROM price_list_items i WHERE i.offer_id=r.offer_id AND i.source_id=r.source_id
        AND i.id>=r.identity_from_item AND i.is_primary AND i.price_list_id IS NOT NULL
    ORDER BY i.id DESC LIMIT 1
"""
_BUSY = text("""
    SELECT EXISTS(
        SELECT 1 FROM processing_jobs
        WHERE kind IN ('spec_pricing','catalog_enrich')
        AND (status='running' OR (status='queued' AND (
            kind='spec_pricing' OR coalesce((progress->>'retry_at')::timestamptz,'-infinity')<=now()
        )))
    )
""")


def _item(row: dict) -> dict:
    """Изолирует собственное описание. В хеш штатного кеша не входит имя общей карточки."""
    fields = {
        k: row[k] for k in ("name", "mpn", "brand", "manufacturer", "category", "description")
    }
    fields["structured"] = sorted(
        (name, value, unit)
        for name, value, unit in raw_parameters({"param": row["params"]})
        if not any(w in key(name) for w in ("цен", "налич", "скидк", "остаток"))
    )
    entry = {k: row[k] for k in (*_IDS, "product_id", "version_id", "observation_id")}
    # Артикул и прежняя выдача проверяются раздельно, так как оба поля изменяемы.
    guard = fingerprint([entry, fields, row["source_item_key"], row["source_revision"]])
    fields["article"] = row["article"]
    signature = input_hash(fields)
    fields["catalog_name"] = fields["name"]
    return dict(
        **entry,
        stamp=(row["offer_stamp"], row["item_stamp"]),
        guard=guard,
        hash=signature,
        fields=fields,
        previous=row["previous"],
        original_article=row["article"],
        source_key=row["source_item_key"],
    )


async def _read(
    conn: AsyncConnection,
    *,
    after: UUID | None = None,
    size: int = 500,
    ids: list[UUID] | None = None,
) -> list[dict]:
    """Не использует DISTINCT по карточкам, ELIGIBLE и прежние состояния извлечения."""
    condition, lock, args = "", "", {"size": size}
    if ids is not None:
        condition, lock, args = (
            "AND o.id=ANY(CAST(:ids AS uuid[]))",
            "FOR UPDATE OF o",
            {"ids": ids, "size": len(ids)},
        )
    elif after is not None:
        condition = "AND o.id>:after"
        args["after"] = after
    query = text(f"""
        WITH page AS MATERIALIZED (
            SELECT o.id AS offer_id, o.source_id, o.supplier_id, o.product_id,
                o.current_version_id AS version_id, o.identity_from_item, o.source_item_key,
                src.revision AS source_revision, o.original_name AS name, o.supplier_article AS article,
                o.mpn_raw AS mpn, o.original_brand AS brand, o.original_manufacturer AS manufacturer,
                o.source_group_path AS category, o.characteristic_extraction AS previous,
                {_OFFER_STAMP} AS offer_stamp
            FROM {OFFER_TABLES} JOIN products p ON p.id=o.product_id
            WHERE {_SCOPE} AND {active_offer_sql()} {condition}
            ORDER BY o.id LIMIT :size {lock}
        )
        SELECT r.*, obs.observation_id, obs.description, obs.params, obs.item_stamp
        FROM page r LEFT JOIN LATERAL (
            SELECT i.id AS observation_id, {_ITEM_STAMP} AS item_stamp,
                i.original_payload->'param' AS params,
                coalesce(i.original_payload->'_identity'->>'technical_characteristics',
                         i.original_payload->>'technical_characteristics',
                         i.original_payload->>'description') AS description
            {_LATEST}
        ) obs ON true ORDER BY r.offer_id
    """)
    return [_item(row) for row in (await conn.execute(query, args)).mappings()]


async def check_stamps(conn: AsyncConnection, expected: dict[UUID, tuple[str, str | None]]) -> None:
    """Под блокировкой каталога сверяет все UUID и версии одним запросом без чтения JSON."""
    statement = text(f"""
        WITH active AS MATERIALIZED (
            SELECT o.id AS offer_id, o.source_id, o.identity_from_item, {_OFFER_STAMP} AS offer_stamp
            FROM {OFFER_TABLES} JOIN products p ON p.id=o.product_id
            WHERE {_SCOPE} AND {active_offer_sql()}
        )
        SELECT r.offer_id, r.offer_stamp, obs.item_stamp
        FROM active r LEFT JOIN LATERAL (
            SELECT {_ITEM_STAMP} AS item_stamp {_LATEST}
        ) obs ON true
    """)
    current = {oid: (offer, item) for oid, offer, item in await conn.execute(statement)}
    if not expected or current != expected:
        raise Conflict("Сантехкомплект изменился во время сверки, повторите repeat")


class Store:
    """Страничный снимок технического входа. На время модели пул остаётся свободен."""

    def __init__(self, engine: AsyncEngine, page_size: int = 500):
        """Размер чтения независим от размера пакета модели."""
        if page_size < 1:
            raise ValueError("Размер страницы должен быть положительным")
        self.engine, self.page_size = engine, page_size

    async def pages(self) -> AsyncIterator[list[dict]]:
        """При повторном проходе заново проверяет активность и редакцию источника."""
        after = None
        while True:
            async with self.engine.connect() as conn:
                page = await _read(conn, after=after, size=self.page_size)
            if not page:
                return
            after = page[-1]["offer_id"]
            yield page
            if len(page) < self.page_size:
                return

    async def busy(self) -> bool:
        """Не конкурирует с обычным обогащением и расчётом спецификаций в очереди."""
        async with self.engine.connect() as conn:
            return bool(await conn.scalar(_BUSY))


def _verified(item: dict, value: dict) -> bool:
    """Сверяет адрес, текущие ревизии и полноту сохранённой выдачи перед заменой."""
    d = dictionary()
    return (
        all(value.get(k) == str(item[k]) for k in _IDS)
        and value.get("hash") == item["hash"]
        and fingerprint(value.get("input")) == fingerprint(item["fields"])
        and value.get("validation_version") == SUPPLIER_VALIDATION_VERSION
        and value.get("prompt_version") == SUPPLIER_PROMPT_VERSION
        and value.get("dictionary_version") == d.version
        and value.get("dictionary_revision") == d.revision
        and bool(value.get("model"))
        and bool(value.get("extracted_at"))
        and value.get("incomplete") is False
        and "stale" not in value
        and isinstance(value.get("facts"), list)
        and isinstance(value.get("issues"), list)
        and all(
            isinstance(f, dict) and f.get("name") and f.get("value") is not None and "unit" in f
            for f in value["facts"]
        )
        and not any(
            isinstance(i, dict) and i.get("category") == "structure" for i in value["issues"]
        )
    )


def _before(item: dict) -> dict:
    """План содержит исходное извлечение и контроль артикула. ЕНС, JDE и первичные наблюдения сохраняются."""
    return dict(
        id=str(item["offer_id"]), article=item["original_article"], extraction=item["previous"]
    )


async def _write(conn: AsyncConnection, rows: list[dict]) -> None:
    """Вызывается после FOR UPDATE и полной проверки страницы, без ценовых записей."""
    changed = await conn.scalars(
        text("""
            UPDATE supplier_offers o SET characteristic_extraction=r.extraction
            FROM jsonb_to_recordset(CAST(:rows AS jsonb)) r(id uuid,extraction jsonb)
            WHERE o.id=r.id RETURNING o.id
        """),
        {"rows": json.dumps(rows, ensure_ascii=False)},
    )
    if {str(oid) for oid in changed} != {r["id"] for r in rows}:
        raise Conflict("Не все проверенные предложения Сантехкомплекта обновлены")


@timed
async def publish_page(
    conn: AsyncConnection,
    page: list[dict],
    replacements: dict[UUID, dict],
    plan_path: Path,
) -> set[UUID]:
    """Публикует только целиком сверенную страницу в транзакции вызывающего."""
    if len(page) != len(replacements) or {i["offer_id"] for i in page} != replacements.keys():
        raise Conflict("Нарушена адресация страницы Сантехкомплекта")
    if not page:
        return set()
    await catalog_lock(conn)
    current = {i["offer_id"]: i for i in await _read(conn, ids=list(replacements))}
    changed, previous, targets = [], [], set()
    for source in page:
        oid = source["offer_id"]
        actual = current.get(oid)
        value = replacements[oid]
        if (
            not actual
            or source["guard"] != actual["guard"]
            or source["hash"] != actual["hash"]
            or not _verified(actual, value)
        ):
            raise Conflict(f"Изменились вход, ревизия или предложение Сантехкомплекта {oid}")
        old = _before(actual)
        new = dict(id=str(oid), article=actual["fields"]["article"], extraction=value)
        if fingerprint(old) == fingerprint(new):
            continue
        if fingerprint(_before(source)) != fingerprint(old):
            raise Conflict(f"Уже изменён результат извлечения Сантехкомплекта {oid}")
        previous.append(dict(guard=actual["guard"], before=old, after=fingerprint(new)))
        changed.append(new)
        targets.add(actual["product_id"])
    if not changed:
        return set()
    payload = dict(schema=1, rows=previous)
    digest = fingerprint(payload)
    try:
        await asyncio.to_thread(save_plan, plan_path, payload)
    except FileExistsError:
        # После сбоя транзакция могла откатиться уже после сохранения адресного плана.
        if fingerprint(json.loads(plan_path.read_text(encoding="utf-8"))) != digest:
            raise Conflict("Путь занят планом возврата другой страницы Сантехкомплекта") from None
    await _write(conn, changed)
    await log(
        conn,
        "santech_repeat_page",
        "santech",
        "succeeded",
        details=dict(snapshot=digest, count=len(changed)),
    )
    return targets


@timed
async def undo_page(conn: AsyncConnection, plan_path: Path) -> set[UUID]:
    """Возвращает ровно сохранённую страницу при неизменных версиях."""
    await catalog_lock(conn)
    payload = json.loads(plan_path.read_text(encoding="utf-8"))
    digest = fingerprint(payload)
    if payload.get("schema") != 1 or not await conn.scalar(
        select(operations.c.id)
        .where(
            operations.c.action == "santech_repeat_page",
            operations.c.details["snapshot"].astext == digest,
        )
        .limit(1)
    ):
        raise Conflict("Нет подтверждения записи этой страницы в журнале")
    ids = [UUID(row["before"]["id"]) for row in payload["rows"]]
    current = {str(item["offer_id"]): item for item in await _read(conn, ids=ids)}
    restore, targets = [], set()
    for row in payload["rows"]:
        old = row["before"]
        actual = current.get(old["id"])
        if not actual or actual["guard"] != row["guard"]:
            raise Conflict("Изменились действующие предложения Сантехкомплекта")
        state = fingerprint(_before(actual))
        if state == fingerprint(old):
            continue
        if state != row["after"]:
            raise Conflict("Не разрешена перезапись более новых результатов Сантехкомплекта")
        restore.append(old)
        targets.add(actual["product_id"])
    if restore:
        await _write(conn, restore)
        await log(
            conn,
            "santech_repeat_undo",
            "santech",
            "succeeded",
            details=dict(snapshot=digest, count=len(restore)),
        )
    return targets
