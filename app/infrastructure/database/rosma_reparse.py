# app/infrastructure/database/rosma_reparse.py
"""Сверка принятой книги РОСМА и адресное исправление описаний без публикации цен."""

import asyncio
import hashlib
import json
import os
from itertools import batched
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.application.source_ports import SourcePriceList
from app.application.timing import timed
from app.domain.catalog import fingerprint, normalized
from app.domain.product_identity import known
from app.infrastructure.database.active_offers import active_offer_sql
from app.infrastructure.database.imports import commercial_hash, price_record
from app.infrastructure.database.jobs import Conflict, log
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.schema import operations
from app.infrastructure.sources.price_formats import tabular_price
from app.infrastructure.sources.rosma import RosmaParser, write_categories
from app.infrastructure.storage import Storage, digest
from app.settings import Settings

_ITEM = (
    "article",
    "mpn",
    "param",
    "series",
    "_identity",
    "_groups",
    "source_code_format",
    "source_group_rows",
    "source_group_hidden",
    "source_group_priced",
    "hidden",
    "issue",
    "_rosma_parser",
)
_ATTRS = ("brand", "model", "series", "size")
_PLAN = "rosma_plan.json"


async def _book(conn: AsyncConnection) -> dict:
    """Выбирает единственную текущую публикацию профиля, без поиска продавца по имени."""
    result = await conn.execute(
        text("""
        SELECT l.id, l.source_id, src.supplier_id, l.price_date, l.filename, l.path, l.sha256,
               l.size, l.parser_version, src.revision, src.config
        FROM price_lists l JOIN supplier_sources src ON src.id=l.source_id
        JOIN suppliers s ON s.id=src.supplier_id
        WHERE l.is_current AND src.config->>'parser'='rosma_xls' AND s.archived_at IS NULL
    """)
    )
    books = result.mappings().all()
    if len(books) != 1 or not books[0]["path"]:
        raise Conflict("Не найден единственный сохранённый действующий прайс РОСМА")
    return dict(books[0])


def _parse(settings: Settings, book: dict) -> SourcePriceList:
    """Читает проверенный оригинал тем же путём, что и при штатном импорте."""
    path = Storage(settings.data_dir).path(book["path"])
    if not path.is_file() or path.stat().st_size != book["size"] or digest(path) != book["sha256"]:
        raise Conflict("Отсутствует оригинал РОСМА либо не совпадает контрольная сумма")
    config = dict(book["config"], original_filename=book["filename"])

    def checkpoint(*_args):
        """Синхронный адресный разбор не создаёт задание импорта."""

    with tabular_price(path, settings, config, checkpoint) as (table, _):
        result = RosmaParser(settings).parse_configured(table, config, checkpoint)
    if result.price_date != book["price_date"] or result.counts.get("errors"):
        raise Conflict("Изменились дата или структура книги РОСМА")
    return result


async def _current(conn: AsyncConnection, book: dict) -> dict[str, dict]:
    """Охват строится по всем действующим предложениям, даже при отсутствии наблюдения."""
    sql = text(f"""
        SELECT o.id, o.source_item_key AS key, o.product_id, o.current_version_id AS version,
               o.sku, o.original_brand, o.original_name, o.supplier_article, o.mpn_raw,
               o.source_group_path, o.source_id, i.id AS item, i.sheet_name, i.row_number,
               i.original_payload, v.value_hash, v.price_unit, v.price_quantity, v.currency,
               v.retail_price, v.price_with_vat, v.vat_mode, v.vat_rate, v.discount_included,
               p.name, p.mpn, p.normalized_mpn,
               (SELECT jsonb_object_agg(a.key,a.value) FROM jsonb_each(p.attributes) AS a
                  WHERE a.key=ANY(CAST(:attrs AS text[]))) AS attrs
        FROM supplier_offers o JOIN products p ON p.id=o.product_id
        JOIN suppliers s ON s.id=o.supplier_id JOIN supplier_sources src ON src.id=o.source_id
        JOIN offer_versions v ON v.id=o.current_version_id AND v.offer_id=o.id
        LEFT JOIN price_list_items i ON i.offer_id=o.id AND i.source_id=o.source_id
           AND i.source_item_key=o.source_item_key AND i.offer_version_id=v.id AND i.is_primary
           AND i.price_list_id=:price AND i.id>=o.identity_from_item
        WHERE o.supplier_id=:supplier AND {active_offer_sql()}
        ORDER BY o.id
    """)
    result = await conn.execute(
        sql, dict(attrs=list(_ATTRS), price=book["id"], supplier=book["supplier_id"])
    )
    rows = {}
    cards = set()
    for row in result.mappings():
        key = row["key"]
        if not row["item"] or row["source_id"] != book["source_id"] or key in rows:
            raise Conflict(f"Нет однозначной связи с принятой строкой РОСМА для {row['id']}")
        if row["product_id"] in cards:
            raise Conflict("Несколько кодов РОСМА уже на одной карточке, нужен адресный разбор")
        rows[key] = dict(row)
        cards.add(row["product_id"])
    if not rows:
        raise Conflict("Нет действующих предложений РОСМА")
    return rows


def _check(row: dict, current: dict) -> None:
    """Сравнивает координаты, идентификаторы, исходные ячейки и все коммерческие условия."""
    val, raw = row["values"], row["raw"]
    original = current["original_payload"]
    expected = price_record(val, "price_list")
    expected["source_terms"] = raw["source_terms"]
    if (
        row["sheet"] != current["sheet_name"]
        or row["row"] != current["row_number"]
        or val["sku"] != current["sku"]
        or val["brand"] != current["original_brand"]
        or any(
            original.get(k) != raw[k]
            for k in (
                "columns",
                "marking",
                "item_code",
                "source_group_path",
                "source_discount",
                "source_retail_gross",
                "discounted_gross",
                "source_terms",
            )
        )
        or any(
            current[k] != expected[k]
            for k in (
                "price_unit",
                "price_quantity",
                "currency",
                "retail_price",
                "price_with_vat",
                "vat_mode",
                "vat_rate",
                "discount_included",
            )
        )
        or current["value_hash"] != commercial_hash(expected)
    ):
        raise Conflict(f"Строка, код или цена РОСМА {row['row']} расходится с рабочей версией")


def _state(current: dict, row: dict | None = None) -> dict:
    """Ограничивает адресный план изменяемыми полями и привязками версии."""
    old = current["original_payload"]
    attrs = current["attrs"] or {}
    fields = ("original_name", "supplier_article", "mpn_raw", "source_group_path")
    offer = {k: current[k] for k in fields}
    card = {k: current[k] for k in ("name", "mpn", "normalized_mpn")}
    item = {k: old[k] for k in _ITEM if k in old}
    if row:
        v = row["values"]
        offer = dict(
            original_name=v["name"],
            supplier_article=v["article"],
            mpn_raw=v["mpn"],
            source_group_path=" / ".join(v["category_path"]),
        )
        raw = row["raw"]
        item = {k: raw[k] for k in _ITEM if k in raw}
        item.update(
            _identity=known(v), _groups=v["category_path"], _rosma_parser=RosmaParser.version
        )
        card = dict(name=v["name"], mpn=v["mpn"], normalized_mpn=normalized(v["mpn"]))
        attrs = {**attrs, **{k: v[k] for k in _ATTRS if v.get(k)}}
    return dict(
        id=str(current["id"]),
        pid=str(current["product_id"]),
        version=str(current["version"]),
        key=current["key"],
        item_id=current["item"],
        value_hash=current["value_hash"],
        offer=offer,
        card=card,
        attrs=attrs,
        payload=item,
    )


def _states(rows: dict[str, dict]) -> list[dict]:
    """Стабильный порядок позволяет воспроизвести сверку после переподключения."""
    return [_state(row) for row in rows.values()]


def _signature(book: dict) -> str:
    """Привязывает адресный план к продавцу, источнику, редакции файла и профиля."""
    return fingerprint(
        {k: book[k] for k in ("supplier_id", "source_id", "id", "sha256", "revision")}
    )


def _sha(lines: list[str]) -> str:
    """Формат для независимой сверки с книгой Windows, без зависимости от упаковки XLS."""
    return hashlib.sha256("\n".join(sorted(lines)).encode()).hexdigest()


def _prepare(doc: SourcePriceList, rows: dict[str, dict]) -> tuple[dict, list[dict], dict]:
    """Сверяет две полные совокупности по ключам, без внутреннего соединения с потерями."""
    parsed = {row["source_key"]: row for row in doc.rows}
    if len(parsed) != doc.counts["product_rows"] or parsed.keys() != rows.keys():
        raise Conflict("Наборы ключей РОСМА действующей публикации и прайса различаются")
    preview, projected, prices = {}, [], []
    for key, current in rows.items():
        row = parsed[key]
        _check(row, current)
        preview[current["id"]] = dict(row["values"], param=row["raw"]["param"])
        projected.append(_state(current, row))
        prices.append(
            "|".join(
                (
                    key,
                    row["values"]["retail_price"],
                    row["raw"]["discounted_gross"],
                    row["raw"]["marking"],
                )
            )
        )
    return (
        preview,
        projected,
        dict(keys_sha256=_sha(list(rows)), prices_markings_sha256=_sha(prices)),
    )


def _save(path: Path, data: dict) -> None:
    """Записывает закрытый отчёт атомарно. Уже созданный план перезаписывать нельзя."""
    with NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as file:
        temp = Path(file.name)
        json.dump(data, file, ensure_ascii=False)
        file.flush()
        os.fsync(file.fileno())
    try:
        if path.name == _PLAN:
            os.link(temp, path)
        else:
            temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


_OFFER_SQL = text("""
    UPDATE supplier_offers o SET original_name=r.offer->>'original_name',
        supplier_article=r.offer->>'supplier_article', mpn_raw=r.offer->>'mpn_raw',
        source_group_path=r.offer->>'source_group_path', updated_at=now()
    FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r(id uuid,pid uuid,version uuid,key text,offer jsonb)
    WHERE o.id=r.id AND o.product_id=r.pid AND o.current_version_id=r.version
      AND o.source_item_key=r.key AND o.source_id=:source
""")
_ITEM_SQL = text("""
    UPDATE price_list_items i SET original_payload=(i.original_payload - CAST(:fields AS text[])) || r.payload
    FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r(id uuid,item_id bigint,version uuid,payload jsonb)
    WHERE i.id=r.item_id AND i.offer_id=r.id AND i.offer_version_id=r.version
      AND i.price_list_id=:price AND i.is_primary
""")
_PRODUCT_SQL = text("""
    UPDATE products p SET name=r.card->>'name',mpn=r.card->>'mpn',
        normalized_mpn=r.card->>'normalized_mpn',
        attributes=(p.attributes - CAST(:attrs AS text[])) || r.attrs, updated_at=now()
    FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r(pid uuid,card jsonb,attrs jsonb)
    WHERE p.id=r.pid AND p.archived_at IS NULL
""")


async def _write(conn: AsyncConnection, book: dict, states: list[dict]) -> None:
    """Обновляет строго перечисленные описания в транзакции внешнего сценария."""
    for batch in batched(states, 250):
        params = dict(
            rows=json.dumps(batch, ensure_ascii=False),
            source=book["source_id"],
            price=book["id"],
            fields=list(_ITEM),
            attrs=list(_ATTRS),
        )
        for query in (_OFFER_SQL, _ITEM_SQL, _PRODUCT_SQL):
            if (await conn.execute(query, params)).rowcount != len(batch):
                raise Conflict("Изменились привязки РОСМА во время применения")
    if (
        _signature(await _book(conn)) != _signature(book)
        or _states(await _current(conn, book)) != states
    ):
        raise Conflict("Контрольное чтение описаний и версий РОСМА расходится с планом")


def _plan(path: Path, book: dict) -> dict:
    """Изменение хотя бы одной исходной привязки запрещает переиспользовать план."""
    if not path.exists():
        raise Conflict("Не выполнена предварительная сверка РОСМА")
    plan = json.loads(path.read_text(encoding="utf-8"))
    if plan["snapshot"] != _signature(book) or plan["before"] != fingerprint(plan["rows"]):
        raise Conflict("План РОСМА повреждён либо относится к другой редакции")
    return plan


def _already_applied(before: list[dict], projected: list[dict], plan: dict) -> bool:
    """Уже перенесённые предложения не записывает повторно, даже если изменился UUID карточки."""
    fields = ("id", "version", "value_hash", "item_id", "key")
    return (
        before == projected
        and len(before) == len(plan["rows"])
        and all(
            all(old[k] == now[k] for k in fields)
            for old, now in zip(plan["rows"], before, strict=True)
        )
    )


@timed
async def rosma_reparse(
    conn: AsyncConnection, settings: Settings, report_dir: Path, *, apply: bool = False
) -> dict[UUID, dict]:
    """Проверяет все строки до записи. Вызывающий пересчитывает сводные факты после объединений."""
    if apply:
        await catalog_lock(conn)
    book = await _book(conn)
    doc = await asyncio.to_thread(_parse, settings, book)
    rows = await _current(conn, book)
    preview, projected, hashes = _prepare(doc, rows)
    path = report_dir / _PLAN
    before = _states(rows)
    if apply:
        plan = await asyncio.to_thread(_plan, path, book)
        if _already_applied(before, projected, plan):
            return preview
        if plan["after"] != fingerprint(projected):
            raise Conflict("Проекция РОСМА изменилась после предварительного расчёта")
        if before != plan["rows"]:
            raise Conflict("Исходные значения РОСМА изменились после расчёта")
        await _write(conn, book, projected)
        await log(
            conn,
            "rosma_reparse",
            "rosma-santech",
            "succeeded",
            supplier_id=book["supplier_id"],
            source_id=book["source_id"],
            object_id=book["id"],
            details=dict(before=plan["before"], after=plan["after"], count=len(projected)),
        )
        return preview
    report_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    stats = await asyncio.to_thread(write_categories, doc, report_dir / "categories.csv")
    if stats["lost_groups"] or stats["names_without_type"] or stats["boundary_errors"]:
        raise Conflict("Не пройдена сверка групп РОСМА")
    summary = dict(
        price_list_id=str(book["id"]),
        source_id=str(book["source_id"]),
        sha256=book["sha256"],
        price_date=str(doc.price_date),
        parser_before=book["parser_version"],
        parser_after=doc.parser_version,
        **stats,
        **hashes,
    )
    if path.exists():
        plan = await asyncio.to_thread(_plan, path, book)
        if not _already_applied(before, projected, plan) and (
            plan["after"] != fingerprint(projected) or plan["rows"] != before
        ):
            raise Conflict("Для изменившихся данных РОСМА нужен отдельный каталог проверки")
    else:
        await asyncio.to_thread(
            _save,
            path,
            dict(
                snapshot=_signature(book),
                before=fingerprint(before),
                after=fingerprint(projected),
                rows=before,
            ),
        )
    _save(report_dir / "rosma_book.json", summary)
    return preview


@timed
async def rosma_rollback(conn: AsyncConnection, report_dir: Path) -> set[UUID]:
    """После обратного переноса связей восстанавливает только описания проверенной редакции."""
    await catalog_lock(conn)
    book = await _book(conn)
    plan = await asyncio.to_thread(_plan, report_dir / _PLAN, book)
    current = await _current(conn, book)
    rows = _states(current)
    if rows != plan["rows"]:
        if fingerprint(rows) != plan["after"]:
            raise Conflict("Откат РОСМА запрещён до восстановления связей либо сменились данные")
        recorded = await conn.scalar(
            select(operations.c.id)
            .where(
                operations.c.action == "rosma_reparse",
                operations.c.result == "succeeded",
                operations.c.object_id == book["id"],
                operations.c.source_id == book["source_id"],
                operations.c.details["after"].astext == plan["after"],
                operations.c.details["before"].astext == plan["before"],
            )
            .limit(1)
        )
        if not recorded:
            raise Conflict("Адресный план РОСМА не совпадает с журналом применения")
        await _write(conn, book, plan["rows"])
        await log(
            conn,
            "rosma_reparse_undo",
            "rosma-santech",
            "succeeded",
            supplier_id=book["supplier_id"],
            source_id=book["source_id"],
            object_id=book["id"],
            details=dict(restored=plan["before"], count=len(rows)),
        )
    return {row["product_id"] for row in current.values()}
