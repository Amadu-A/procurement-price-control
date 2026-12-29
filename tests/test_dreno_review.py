# tests/test_dreno_review.py
"""Адресное разделение двух входных фланцев DRENO B4 в изолированной PostgreSQL."""

import os
from uuid import uuid4

import pytest
from openpyxl import Workbook
from sqlalchemy import func, select, text, update

from app.infrastructure.database import identity_review, rosma_run
from app.infrastructure.database.characteristics import refresh_products
from app.infrastructure.database.imports import Publisher
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.product_identity import ProductIdentityRepository, canonical_id
from app.infrastructure.database.rosma_rollback import save_plan
from app.infrastructure.database.schema import (
    jobs,
    mappings,
    observations,
    offers,
    price_lists,
    products,
    sources,
    versions,
)
from tests.test_active_catalog import _add
from tests.test_fiztech_postgres import db as db
from tests.test_pump_books import parse
from tests.test_rosma_matching_postgres import _make, _prices, _supplier

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная PostgreSQL"
)

_NAME = "Комплект подключения DRENO B4"
_PN6, _PN10 = 10011509, 10011514


def _book(settings, folder, *lines):
    book = Workbook()
    sheet = book.active
    sheet.title = "ПРАЙС"
    sheet.append(["Бренд", "Тип", "Классификация", "Артикул", "Модель", "Розница", "Акция с НДС"])
    for code, price in lines:
        sheet.append(["DRENO", "Coupling set", "АТМ", code, "B4", price])
        sheet.cell(sheet.max_row, 6).number_format = "0.00 [$€-1]"
    return parse(settings, folder, book, "electropompa")


async def _links(conn, ids):
    stmt = select(offers.c.id, offers.c.product_id).where(offers.c.id.in_(ids))
    return dict((await conn.execute(stmt)).all())


@pytest.fixture
async def dreno_case(db, tmp_path, monkeypatch):
    """Воспроизводит старую карточку с одинаковыми моделью и ценой без фланца в названии."""
    c, conn = db
    await c.terms.initialize()
    await c.terms.pin()
    build = tmp_path / "BUILD_SHA"
    build.write_text("b" * 40)
    monkeypatch.setattr(rosma_run, "_BUILD", build)
    monkeypatch.setenv("PPC_RUN_SHA", "b" * 40)
    await conn.execute(text("SET LOCAL TIME ZONE 'UTC'"))
    series = await _supplier(conn)
    await conn.execute(
        update(sources)
        .where(sources.c.id == series[1])
        .values(adapter="generic", code="electropompa_xlsx", config={"parser": "electropompa"})
    )
    pid, ids = None, []
    doc = _book(c.settings, tmp_path, (_PN6, 300), (_PN10, 300))
    for row in doc.rows:
        raw = row["raw"]
        old = {k: raw[k] for k in ("name", "brand", "article", "model", "series", "unit", "mpn")}
        assert old["name"] == _NAME
        pid, oid = await _make(conn, series, old, product=pid)
        ids.append(oid)
        await conn.execute(
            update(offers)
            .where(offers.c.id == oid)
            .values(
                source_item_key=row["source_key"], source_group_path="DRENO / Coupling set / АТМ"
            )
        )
        await conn.execute(
            update(versions)
            .where(versions.c.offer_id == oid)
            .values(
                source_type="price_list",
                price_with_vat=None,
                retail_price=300,
                currency="EUR",
                vat_mode="unknown",
                price_unit="компл.",
            )
        )
        await conn.execute(
            update(observations)
            .where(observations.c.offer_id == oid)
            .values(
                source_item_key=row["source_key"],
                sheet_name=row["sheet"],
                row_number=row["row"],
                original_payload=dict(raw, _identity=old, _groups=row["values"]["category_path"]),
            )
        )
    anchor = [str(series[1]), f"DRENO|{_PN6}|B4"]
    await conn.execute(
        update(products)
        .where(products.c.id == pid)
        .values(
            mpn="B4",
            normalized_mpn="b4",
            unit="компл.",
            attributes=dict(
                brand="DRENO", model="B4", series="Coupling set", identity_anchor=anchor
            ),
        )
    )
    current = {row[0]: row[1] for row in await _prices(conn, ids)}
    members = list(map(str, ids))
    entry = dict(
        action="split",
        cards=[str(pid)],
        members=members,
        ids=members,
        versions=[str(current[oid]) for oid in ids],
        partition=[[member] for member in members],
        reason="В одной серии DRENO B4 два разных входных присоединения DN65 PN6 и DN65 PN10",
    )
    save_plan(tmp_path / "approved.json", {"dreno": entry})
    return conn, series, pid, ids


async def test_dreno_protected_mapping(dreno_case, tmp_path):
    conn, _, pid, ids = dreno_case
    mapping = await _add(
        conn,
        mappings,
        product_id=pid,
        onec_guid=uuid4(),
        confirmed_by="test",
        mapping_method="manual",
        evidence={},
    )
    with pytest.raises(Conflict):
        await identity_review.review(conn, tmp_path)
    assert not (tmp_path / "review.json").exists()
    assert await _links(conn, ids) == dict.fromkeys(ids, pid)
    assert (
        await conn.scalar(
            select(mappings.c.product_id).where(
                mappings.c.id == mapping, mappings.c.revoked_at.is_(None)
            )
        )
        == pid
    )


@pytest.mark.parametrize("after_preview", [False, True])
async def test_dreno_rejects_wrong_article_in_cell(dreno_case, tmp_path, after_preview):
    """Код предложения не заменяет доказательство из ячейки D исходной книги."""
    conn, _, pid, ids = dreno_case
    if after_preview:
        await identity_review.review(conn, tmp_path)
    changed = observations.c.offer_id == (ids[1] if after_preview else ids[0])
    raw = await conn.scalar(select(observations.c.original_payload).where(changed))
    raw["columns"]["D"] = _PN6 if after_preview else _PN10
    await conn.execute(update(observations).where(changed).values(original_payload=raw))
    with pytest.raises(Conflict):
        await identity_review.review(conn, tmp_path, apply=after_preview)
    assert (tmp_path / "review.json").exists() == after_preview
    assert await _links(conn, ids) == dict.fromkeys(ids, pid)
    assert not list(tmp_path.glob("return-*.json"))


async def _check_cards(conn, original, other):
    repo = ProductIdentityRepository(conn.engine, 100)
    plan, cards = await repo.plan(conn, product_ids={original, other})
    assert not plan.moves and not plan.redirects and not plan.replaced
    assert plan.reasons["dreno_inlet"] == 1
    for pid, pressure in ((original, 6), (other, 10)):
        inlet = f"DN65 PN{pressure}"
        assert f"вход {inlet}" in cards[pid]["name"]
        attrs = await conn.scalar(select(products.c.attributes).where(products.c.id == pid))
        (source,) = attrs["characteristic_provenance"]["sources"]
        proof = source["variant_source"]
        assert proof["article"] == str(_PN6 if pressure == 6 else _PN10)
        assert proof["sheet"] == "ПРАЙС" and proof["cell"].startswith("D")
        assert proof["source"].endswith("#page=34") and inlet in proof["evidence"]
        assert [f["value"] for f in attrs["characteristics"] if f["name"] == "Размер входа"] == [
            inlet
        ]


@pytest.fixture
async def separated(dreno_case, tmp_path):
    conn, series, pid, ids = dreno_case
    prices = await _prices(conn, ids)
    history = await identity_review._observations(conn, ids)
    preview = await identity_review.review(conn, tmp_path)
    assert preview["moves"] == 1 and not preview["redirects"]
    assert await _links(conn, ids) == dict.fromkeys(ids, pid)
    result = await identity_review.review(conn, tmp_path, apply=True)
    assert result["moves"] == result["created"] == 1 and not result["repeat_moves"]
    assert not result["refreshed"] and not result["aliases"]
    pair = await _links(conn, ids)
    assert pair[ids[0]] == pid != pair[ids[1]]
    assert await _prices(conn, ids) == prices
    assert await identity_review._observations(conn, ids) == history
    await _check_cards(conn, pid, pair[ids[1]])
    return conn, series, ids, pair, tmp_path / result["journal"], history


async def test_dreno_undo(separated):
    conn, _, ids, pair, journal, history = separated
    pid, other = (pair[oid] for oid in ids)
    assert (await identity_review.undo(conn, journal))["restored"]
    assert await _links(conn, ids) == dict.fromkeys(ids, pid)
    assert await canonical_id(conn, other) == pid
    assert await conn.scalar(select(products.c.name).where(products.c.id == pid)) == _NAME
    assert await identity_review._observations(conn, ids) == history


async def _publish(conn, series, doc):
    seller, sid, previous = series
    source = (await conn.execute(select(sources).where(sources.c.id == sid))).mappings().one()
    await conn.execute(
        update(price_lists).where(price_lists.c.id == previous).values(is_current=False)
    )
    job = await _add(conn, jobs, source_id=sid, kind="upload", status="succeeded", actor="test")
    current = await _add(
        conn,
        price_lists,
        source_id=sid,
        job_id=job,
        sha256=uuid4().hex * 2,
        filename="next.xlsx",
        size=1,
        origin="manual",
        received_at=func.now(),
        is_current=True,
        parser_version="test",
        summary={},
    )
    publisher = Publisher(100, ProductIdentityRepository(conn.engine, 100))
    counts = await publisher.publish(conn, dict(source), doc, current, previous)
    return (seller, sid, current), counts


async def test_dreno_repeat_return_and_unknown_inlet(separated, settings, tmp_path):
    """Новая цена, возврат кода и продавец без указания входного фланца."""
    conn, series, ids, pair, journal, _ = separated
    pid, other = (pair[oid] for oid in ids)
    first = (_PN6, 305)
    doc = _book(settings, tmp_path, first, (_PN10, 315))
    series, changed = await _publish(conn, series, doc)
    assert changed["new_versions"] == 2 and not changed["new_offers"]
    assert await _links(conn, ids) == pair
    with pytest.raises(Conflict):
        await identity_review.undo(conn, journal)
    available = select(offers.c.is_available_in_source).where(offers.c.id == ids[1])
    series, missing = await _publish(conn, series, _book(settings, tmp_path, first))
    assert missing["disabled_items"] == 1 and await conn.scalar(available) is False
    assert await _links(conn, ids) == pair
    doc = _book(settings, tmp_path, (_PN10, 320), first)
    _, returned = await _publish(conn, series, doc)
    assert not returned["new_offers"] and await conn.scalar(available) is True
    assert await _links(conn, ids) == pair
    await refresh_products(conn, [pid, other])
    await _check_cards(conn, pid, other)
    history = await conn.execute(
        select(versions.c.retail_price, observations.c.original_payload)
        .join_from(observations, versions, observations.c.offer_version_id == versions.c.id)
        .where(observations.c.offer_id == ids[1])
        .order_by(observations.c.id)
    )
    assert [(p, raw["columns"]["D"]) for p, raw in history] == [
        (300, _PN10),
        (315, _PN10),
        (320, _PN10),
    ]
    third, _ = await _make(
        conn, await _supplier(conn), dict(brand="DRENO", name=_NAME, mpn="B4", article="dealer-B4")
    )
    repo = ProductIdentityRepository(conn.engine, 100)
    plan, _ = await repo.plan(conn, product_ids={pid, other, third})
    assert not plan.moves and not plan.redirects and not plan.replaced
