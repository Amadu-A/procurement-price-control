# tests/test_rosma_matching_postgres.py
"""Сверка предложений и адресный откат в изолированной PostgreSQL."""

import json
import os
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text, update

from app.infrastructure.database.imports import Publisher
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.product_identity import (
    ProductIdentityRepository,
    canonical_id,
)
from app.infrastructure.database.rosma_matching import plan_rosma_matches
from app.infrastructure.database.rosma_rollback import apply_with_rollback, undo_matches
from app.infrastructure.database.schema import (
    allocations,
    candidates,
    items,
    jobs,
    mappings,
    offers,
    price_lists,
    products,
    sessions,
    sources,
    suppliers,
    versions,
)
from app.infrastructure.sources.santech.parser import SantechParser
from tests.test_active_catalog import _add, _offer, _series
from tests.test_fiztech_postgres import db as db
from tests.test_rosma_book import parse
from tests.test_rosma_matching import CODE, FACTORY, SELLER

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная PostgreSQL"
)


async def _supplier(conn, factory=False):
    """Создаёт независимую серию с действующим снимком."""
    supplier = await _add(
        conn, suppliers, name="РОСМА" if factory else "Продавец " + uuid4().hex, slug=uuid4().hex
    )
    series = await _series(conn, supplier)
    await conn.execute(
        update(sources)
        .where(sources.c.id == series[1])
        .values(
            adapter="generic" if factory else "santech",
            config={"parser": "rosma_xls"} if factory else {},
        )
    )
    return series


async def _make(conn, series, values, product=None, *, active=True, price=750):
    """Сохраняет независимую цену и исходное описание предложения."""
    pid = product or await _add(
        conn,
        products,
        name=values["name"],
        identity_key=uuid4().hex,
        attributes={"brand": values["brand"]},
    )
    oid = UUID(await _offer(conn, series, pid, price, article=values.get("article"), active=active))
    await conn.execute(
        update(offers)
        .where(offers.c.id == oid)
        .values(
            original_name=values["name"],
            original_brand=values["brand"],
            mpn_raw=values.get("mpn"),
            sku=values.get("sku"),
        )
    )
    return pid, oid


async def _prices(conn, ids):
    """Сверяет как сами ценовые версии, так и текущие ссылки на них."""
    return set(
        await conn.execute(
            select(
                offers.c.id, offers.c.current_version_id, versions.c.id, versions.c.price_with_vat
            )
            .join_from(offers, versions, versions.c.offer_id == offers.c.id)
            .where(offers.c.id.in_(ids))
        )
    )


async def _draft(conn, pid, oid):
    """Проверяет восстановление ранее подготовленного черновика."""
    ident = await _add(
        conn,
        sessions,
        external_need_id=uuid4().hex,
        external_revision="1",
        comparison_currency="RUB",
        tax_comparison_mode="with_vat",
        status="previewed",
        revision=7,
        initiated_by="test",
        preview={"saved": True},
        request_hash="a" * 64,
    )
    line = await _add(
        conn,
        items,
        session_id=ident,
        external_line_id="1",
        original_name="Термометр",
        required_quantity=2,
        already_ordered_quantity=0,
        original_payload={},
    )
    version = await conn.scalar(select(offers.c.current_version_id).where(offers.c.id == oid))
    candidate = await _add(
        conn,
        candidates,
        item_id=line,
        product_id=pid,
        offer_version_id=version,
        match_method="test",
        match_status="confirmed",
        evidence={},
    )
    allocation = await _add(
        conn,
        allocations,
        item_id=line,
        candidate_id=candidate,
        offer_version_id=version,
        allocated_quantity=2,
        excess_confirmed=False,
        calculation_snapshot={"total": "1500.2"},
    )
    return ident, allocation


async def test_live_transfer_regression_and_guarded_partial_rollback(db, tmp_path):
    """Сохраняет UUID и историю, не перезаписывает правки после применения."""
    _, conn = db
    main = await _supplier(conn, True)
    p1, o1 = await _make(conn, main, dict(FACTORY, sku=CODE))
    p2, o2 = await _make(conn, await _supplier(conn), SELLER, price=Decimal("750.10"))
    p3, _ = await _make(
        conn,
        await _supplier(conn),
        dict(
            SELLER,
            name="Подшипник DINROLL 22330MW33 6000000002404",
            brand="DINROLL",
            article="6000000002404",
        ),
    )
    await _make(conn, await _supplier(conn), SELLER, active=False)
    initial = await _prices(conn, [o1, o2])
    plan = await plan_rosma_matches(conn, main[0])
    assert plan.summary["status"]["new"] == 1 and plan.rows[0]["candidates"] == 1
    [(old, target)] = list(plan.plan.redirects.items())
    assert {old, target} == {p1, p2}
    alias = await _add(
        conn,
        products,
        name="Прежняя карточка",
        identity_key=uuid4().hex,
        archived_at=func.now(),
        attributes={"merged_into": str(old)},
    )
    session, allocation = await _draft(conn, p2, o2)
    guid = uuid4()
    for pid in (old, target):
        await _add(
            conn,
            mappings,
            product_id=pid,
            onec_guid=guid,
            mapping_method="manual",
            confirmed_by="test",
            evidence={},
        )
    path = tmp_path / "rollback.json"
    plan = await plan_rosma_matches(conn, main[0])
    with pytest.raises(Conflict):
        await apply_with_rollback(conn, main[0], "0" * 64, path)
    assert not path.exists()
    result = await apply_with_rollback(conn, main[0], plan.digest, path)
    assert len(result.plan.moves) == 1 and initial == await _prices(conn, [o1, o2])
    assert await canonical_id(conn, alias) == await canonical_id(conn, old) == target
    assert await canonical_id(conn, p3) == p3
    assert (
        await conn.scalar(select(products.c.name).where(products.c.id == target)) == FACTORY["name"]
    )
    assert await conn.scalar(select(sessions.c.status).where(sessions.c.id == session)) == "draft"
    assert (
        await conn.scalar(
            select(allocations.c.calculation_snapshot).where(allocations.c.id == allocation)
        )
        is None
    )
    again = await plan_rosma_matches(conn, main[0])
    assert again.summary["status"]["already"] == 1 and not again.plan.moves
    await apply_with_rollback(conn, main[0], again.digest, path)
    assert (await undo_matches(conn, path))["state"] == "ready"
    altered = tmp_path / "changed.json"
    altered.write_text(
        json.dumps({**json.loads(path.read_text(encoding="utf-8")), "products": []}),
        encoding="utf-8",
    )
    with pytest.raises(Conflict):
        await undo_matches(conn, altered, apply=True)
    async with conn.begin_nested() as tx:
        await conn.execute(
            update(products).where(products.c.id == target).values(name="Новая редакция")
        )
        with pytest.raises(Conflict):
            await undo_matches(conn, path, apply=True)
        await tx.rollback()
    assert (await undo_matches(conn, path, apply=True))["state"] == "restored"
    assert (await undo_matches(conn, path, apply=True))["state"] == "already_restored"
    assert await canonical_id(conn, alias) == old and await canonical_id(conn, old) == old
    assert (
        await conn.scalar(select(sessions.c.status).where(sessions.c.id == session)) == "previewed"
    )
    assert await conn.scalar(
        select(allocations.c.calculation_snapshot).where(allocations.c.id == allocation)
    ) == {"total": "1500.2"}
    assert initial == await _prices(conn, [o1, o2])
    assert set(
        await conn.scalars(
            select(mappings.c.product_id).where(
                mappings.c.onec_guid == guid, mappings.c.revoked_at.is_(None)
            )
        )
    ) == {old, target}


@pytest.mark.parametrize(
    "reason", ["onec_conflict", "foreign_member", "sku_only", "duplicate_brand", "old_conflict"]
)
async def test_refusals_do_not_split_or_move_other_products(db, reason):
    """Конфликт транзитивной связи, чужой код или несовместимая привязка блокируют перенос."""
    _, conn = db
    main = await _supplier(conn, True)
    p1, _ = await _make(conn, main, dict(FACTORY, sku=CODE))
    other = dict(SELLER)
    if reason == "sku_only":
        other.update(sku=CODE, article=None, name="Термометр")
    if reason == "duplicate_brand":
        other.update(brand="Спецавтоматика")
    p2, _ = await _make(conn, await _supplier(conn), other)
    if reason == "onec_conflict":
        for pid in (p1, p2):
            await _add(
                conn,
                mappings,
                product_id=pid,
                onec_guid=uuid4(),
                mapping_method="manual",
                confirmed_by="test",
                evidence={},
            )
    elif reason in ("foreign_member", "old_conflict"):
        await _make(
            conn,
            await _supplier(conn),
            dict(SELLER, name=SELLER["name"].replace("64мм", "80мм")),
            p1 if reason == "old_conflict" else p2,
        )
    result = await plan_rosma_matches(conn, main[0])
    assert not result.plan.redirects and not result.plan.moves and result.conflicts
    if reason == "onec_conflict":
        assert result.conflicts[0]["reason"] == "onec_conflict"
    if reason == "old_conflict":
        assert result.conflicts[0]["old_link"] and result.rows[0]["status"] == "already"


@pytest.mark.parametrize("factory_first", [True, False])
async def test_parser_publication_in_either_order_and_repeat(
    db, settings, tmp_path, xlsx, factory_first
):
    """Публикует две синтетические книги, затем повторяет неизменные входы."""
    _, conn = db
    producer = await _supplier(conn, True)
    seller = await _supplier(conn)
    source_ids = [producer[1], seller[1]]
    publisher = Publisher(100, ProductIdentityRepository(conn.engine, 100))
    path = tmp_path / "dealer.xlsx"
    code = "УТ-00000092"
    path.write_bytes(
        xlsx(
            [
                ["Прайс от 06.02.2026"],
                [
                    "Номер ЕНС",
                    "Номер JDE",
                    "Артикул",
                    "Наименование",
                    "Ед. изм.",
                    "Бренд",
                    "Цена с НДС",
                ],
                [
                    "3805-00112",
                    "011-0753",
                    code,
                    SELLER["name"].replace(CODE, code),
                    "шт",
                    "РОСМА",
                    750.10,
                ],
            ]
        )
    )

    async def publish(series, again=False):
        supplier, source_id, price = series
        previous = None
        if again:
            previous = price
            await conn.execute(
                update(price_lists).where(price_lists.c.id == price).values(is_current=False)
            )
            job = await _add(
                conn, jobs, source_id=source_id, kind="upload", status="succeeded", actor="test"
            )
            price = await _add(
                conn,
                price_lists,
                source_id=source_id,
                job_id=job,
                sha256="b" * 64,
                filename="input.xlsx",
                size=1,
                origin="manual",
                received_at=func.now(),
                is_current=True,
                parser_version="test",
                summary={},
            )
        source = dict(
            (await conn.execute(select(sources).where(sources.c.id == source_id))).mappings().one()
        )
        parsed = (
            parse(settings, tmp_path / "factory.xlsx")
            if supplier == producer[0]
            else SantechParser(settings).parse(path, lambda *_: None)
        )
        return await publisher.publish(conn, source, parsed, price, previous)

    order = (producer, seller) if factory_first else (seller, producer)
    for series in order:
        await publish(series)

    async def pairs():
        return (
            await conn.execute(
                select(offers.c.product_id, offers.c.id, offers.c.current_version_id)
                .where(offers.c.source_id.in_(source_ids), offers.c.supplier_article == code)
                .order_by(offers.c.id)
            )
        ).all()

    initial = await pairs()
    assert len(initial) == 2 and initial[0].product_id == initial[1].product_id
    target = initial[0].product_id
    assert await conn.scalar(select(products.c.name).where(products.c.id == target)) == FACTORY[
        "name"
    ].replace(CODE, code)
    await conn.execute(
        text("DELETE FROM product_index_changes WHERE product_id=:pid"), {"pid": target}
    )
    for series in order:
        summary = await publish(series, True)
        assert not summary["new_products"] and not summary["new_versions"]
    assert await pairs() == initial
    assert not await conn.scalar(
        text("SELECT count(*) FROM product_index_changes WHERE product_id=:pid"), {"pid": target}
    )
