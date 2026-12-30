# tests/test_newinex_cycle.py
"""Повторная публикация NEWINEX на отдельной PostgreSQL с откатом внешней транзакции."""

import os
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy import insert, select, update

from app.application.import_profile import import_hashes
from app.application.source_ports import SourceFormatError
from app.infrastructure.database.characteristics import refresh_products
from app.infrastructure.database.enrichment_inputs import inputs, next_products
from app.infrastructure.database.schema import (
    enrichment_items,
    observations,
    offers,
    price_lists,
    products,
    sources,
    suppliers,
    versions,
)
from tests.newinex_books import dump, workbook
from tests.test_fiztech_postgres import db as db
from tests.test_specification_commercial import line, priced

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"),
    reason="Нужна отдельная PostgreSQL procurement_quality с применёнными миграциями",
)

FILE = "price_Ньюинекс_19112026.xlsx"
SHEET = "УПП SRM-B-XX"
BASE = "SRM-B-0,75"
EDITED = "SRM-B-18,5"
MANUAL = "Ручное наименование закупщика"
MISSING = "SRM-B-37"
FILTER = "NFI-0450-0,4S 450A"


async def _source(conn):
    supplier, sid = uuid4(), uuid4()
    await conn.execute(
        insert(suppliers).values(id=supplier, slug=f"newinex-{supplier}", name="Ньюинекс")
    )
    await conn.execute(
        insert(sources).values(
            id=sid,
            supplier_id=supplier,
            name="NEWINEX",
            code="newinex-manual",
            adapter="generic",
            kind="xlsx",
            enabled=False,
            full_catalog=True,
            config=dict(parser="newinex_xlsx", commercial={"currency": "RUB"}),
        )
    )
    return supplier, sid


async def _upload(c, sid, content, filename=FILE, *, invalid=False):
    job_id = uuid4()
    c.storage.staging(job_id).write_bytes(content)
    await c.jobs.enqueue(
        sid,
        "operator",
        job_id=job_id,
        filename=filename,
        request_sha256=sha256(content).hexdigest(),
    )
    job, source = await c.jobs.claim(job_id)
    assert job["kind"] == "upload"
    if invalid:
        with pytest.raises(SourceFormatError) as error:
            await c.import_price.execute(job, source, c.jobs.progress)
        await c.import_store.finish(job, error=str(error.value))
    else:
        await c.import_price.execute(job, source, c.jobs.progress)
    result = await c.jobs.get(job_id)
    assert result["status"] == ("failed" if invalid else "succeeded"), result["error"]
    return result["progress"]


async def _state(conn, sid):
    query = (
        select(
            offers.c.id,
            offers.c.product_id,
            offers.c.supplier_article,
            offers.c.original_name,
            offers.c.current_version_id,
            offers.c.is_available_in_source,
            offers.c.characteristic_extraction,
            products.c.name,
            versions.c.listed_price,
            versions.c.wholesale_price,
            versions.c.source_terms,
        )
        .join_from(offers, versions, versions.c.id == offers.c.current_version_id)
        .join(products, products.c.id == offers.c.product_id)
        .where(offers.c.source_id == sid)
    )
    records = (await conn.execute(query)).all()
    rows = {r.supplier_article: r for r in records}
    assert len(records) == len(rows) == 34
    return rows


async def _legacy(c, conn, sid, before):
    """Та же книга принята старым профилем. У второй карточки уже правили имя."""
    snapshot = await c.import_store.previous(sid)
    source = await c.catalog.get_source(sid)
    legacy = import_hashes(source, "newinex-v1")
    await conn.execute(
        update(price_lists)
        .where(price_lists.c.id == snapshot["id"])
        .values(parser_version="newinex-v1", summary={**snapshot["summary"], **legacy})
    )
    for code in (BASE, EDITED):
        old_name = f"Устройство плавного пуска NEWINEX {code}"
        await conn.execute(
            update(offers)
            .where(offers.c.id == before[code].id)
            .values(
                original_name=old_name,
                source_details=None,
                characteristic_extraction=dict(hash="old", facts=[], issues=[], incomplete=False),
            )
        )
        await conn.execute(
            update(products)
            .where(products.c.id == before[code].product_id)
            .values(name=MANUAL if code == EDITED else old_name)
        )
    # В старой редакции доверяли колонке C, а не току подтверждённого исполнения.
    high = before[FILTER]
    original = observations.c.offer_id == high.id
    raw = await conn.scalar(select(observations.c.original_payload).where(original))
    current = next(f for f in raw["param"] if f["name"] == "Номинальный ток")
    current["value"] = "420"
    await conn.execute(update(observations).where(original).values(original_payload=raw))
    await conn.execute(update(offers).where(offers.c.id == high.id).values(source_details=None))
    await refresh_products(conn, {high.product_id})
    card = await c.catalog.product(high.product_id)
    assert _facts(card)["Номинальный ток"] == "420"
    return legacy["import_profile_hash"]


def _facts(card):
    return {f["name"]: f["value"] for f in card["attributes"]["characteristics"]}


async def _no_vlm(conn, supplier, rows):
    ids = {r.product_id for r in rows.values()}
    assert not await inputs(conn, ids, supplier, all_offers=True)
    assert not await next_products(conn, None, 1, supplier)
    assert not await conn.scalar(
        select(enrichment_items.c.product_id).where(enrichment_items.c.product_id.in_(ids))
    )
    assert all(r.characteristic_extraction is None for r in rows.values())


async def _search(c, supplier, sid, rows):
    async def found(query):
        page = await c.catalog.search(query, supplier, None, sid, 1, 50)
        return {r["id"] for r in page["items"]}

    assert rows[BASE].product_id in await found(BASE)
    assert rows[BASE].product_id in await found(rows[BASE].original_name)
    high = rows[FILTER].product_id
    assert high in await found("Номинальный ток 450 А")
    low = await found("Номинальный ток 420 А")
    assert high not in low and rows["NFI-0420-0,4S 420A"].product_id in low
    card = await c.catalog.product(high)
    facts = _facts(card)
    assert facts["Номинальный ток"] == "450"
    assert "Мощность двигателя" not in facts


async def _price(c, row, base, oem):
    assert row.listed_price == base and row.wholesale_price is None
    detail = await c.catalog.product_detail(row.product_id)
    [item] = detail["selected"]
    assert Decimal(item["quote"]["amount"]) == base and item["quote"]["label"] == "Прайс"
    assert Decimal(item["terms_source_terms"]["oem_price"]) == Decimal(oem)
    assert not item["terms_source_terms"]["oem_confirmed"]
    grouped, _ = await c.spec_catalog.commercial([row.product_id])
    choice = priced(line("2"), *grouped[str(row.product_id)])
    assert choice["source_field"] == "listed_price"
    assert Decimal(choice["total"]) == 2 * base


async def test_manual_upgrade_repeat_two_tariffs_and_rollback(db, monkeypatch):
    c, conn = db
    monkeypatch.setattr(c.models, "extract_catalog", lambda *_: pytest.fail("Запрос NEWINEX к VLM"))
    supplier, sid = await _source(conn)
    book = workbook()
    content = dump(book)
    await _upload(c, sid, content, "price_Ньюинекс_2026.xlsx")
    before = await _state(conn, sid)
    old_hash = await _legacy(c, conn, sid, before)
    changed = await _upload(c, sid, content)
    assert changed["import_profile_hash"] != old_hash
    assert changed["new_offers"] == changed["new_products"] == 0
    snapshot = await c.import_store.previous(sid)
    assert snapshot["sha256"] == sha256(content).hexdigest() and snapshot["price_date"] is None
    assert snapshot["summary"]["newinex_file_date"] == "2026-11-19"
    rows = await _state(conn, sid)
    assert all(rows[k][:2] == before[k][:2] for k in rows)
    assert rows[BASE].name == rows[BASE].original_name and "175х95х92" in rows[BASE].name
    assert rows[EDITED].name == MANUAL and "18 кВт" in rows[EDITED].original_name
    await _no_vlm(conn, supplier, rows)
    await _search(c, supplier, sid, rows)
    await _price(c, rows[BASE], 12343, "9257.25")
    assert (await _upload(c, sid, content))["unchanged_file"]
    assert (await c.import_store.previous(sid))["id"] == snapshot["id"]
    assert await _state(conn, sid) == rows

    original_version = rows[BASE].current_version_id
    for cell, value, base in (("F5", 8001, 12343), ("E5", 12400, 12400)):
        book[SHEET][cell] = value
        assert (await _upload(c, sid, dump(book)))["new_versions"] == 1
        current = await _state(conn, sid)
        assert current[BASE].current_version_id != rows[BASE].current_version_id
        assert current[EDITED].name == MANUAL
        await _price(c, current[BASE], base, "8001")
        rows = current
    history = await conn.scalar(
        select(versions.c.source_terms).where(versions.c.id == original_version)
    )
    assert history["oem_price"] == "9257.25"

    broken = workbook()
    broken.remove(broken["Входные дроссели"])
    current_id = (await c.import_store.previous(sid))["id"]
    await _upload(c, sid, dump(broken), invalid=True)
    assert (await c.import_store.previous(sid))["id"] == current_id
    assert await _state(conn, sid) == rows

    # Возврат в новой редакции с отличающейся контрольной суммой.
    book[SHEET]["B1"] = "Новая редакция"
    restored = dump(book)
    book[SHEET].delete_rows(7)
    assert (await _upload(c, sid, dump(book)))["disabled_items"] == 1
    assert not (await _state(conn, sid))[MISSING].is_available_in_source
    await _upload(c, sid, restored)
    final = await _state(conn, sid)
    assert all(r.is_available_in_source and r[:2] == before[k][:2] for k, r in final.items())
    await _no_vlm(conn, supplier, final)
