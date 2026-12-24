# tests/test_active_flows.py
"""Активность на этапах закупки, подтверждения заказов и обогащения."""

import os
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, update

from app.application.vi_openapi import ADAPTER, BASE
from app.domain.catalog_characteristics import visible_attributes
from app.infrastructure.database.characteristics import file_fields, read_sources
from app.infrastructure.database.enrichment_inputs import inputs, next_products
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.schema import (
    observations,
    offers,
    products,
    sources,
    suppliers,
    versions,
)
from app.infrastructure.database.term_refresh import select_batch
from app.presentation.business_api import ReviewInput
from app.presentation.schemas import Need
from tests.test_active_catalog import _add, _offer, _series
from tests.test_fiztech_postgres import db as db

postgres = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная PostgreSQL procurement_quality"
)


def test_card_provenance_keeps_only_active_sources():
    group = ["retired", "sku"]
    active = dict(signature=["active", "src1"], group=["seller", "part"])
    inactive = dict(signature=["withdrawn", "src2"], group=group)
    meta = dict(
        sources=[inactive, active],
        reference_group=group,
        authoritative=True,
        text_sources=[dict(offer_id="withdrawn", supplier_id="retired"), dict(offer_id="active")],
    )
    attrs = dict(
        identity_anchor=["src2", "sku"],
        brand="Производитель",
        characteristic_text="retired",
        characteristic_provenance=meta,
        characteristics=[dict(name="Тип", value="Кран")],
    )
    actual = visible_attributes(attrs, {"active"})
    assert actual["characteristic_provenance"] == dict(
        sources=[active],
        text_sources=[dict(offer_id="active")],
        reference_group=None,
        authoritative=False,
    )
    assert "characteristic_text" not in actual and "identity_anchor" not in actual
    assert (
        actual["brand"] == attrs["brand"] and actual["characteristics"] == attrs["characteristics"]
    )
    assert meta["reference_group"] == group and meta["sources"] == [inactive, active]


@postgres
async def test_archive_between_match_and_confirm(db):
    c, conn = db
    sid = await _add(conn, suppliers, slug=uuid4().hex, name="Завод")
    series = await _series(conn, sid)
    name = "Клапан " + uuid4().hex
    pid = await _add(conn, products, identity_key=uuid4().hex, name=name, attributes={})
    oid = UUID(await _offer(conn, series, pid, 500))
    terms = dict(payment_terms="Предоплата", delivery_terms="Самовывоз")
    await conn.execute(update(versions).where(versions.c.offer_id == oid).values(**terms))
    org = uuid4()
    need = Need(
        external_need_id=str(uuid4()),
        external_revision="1",
        organization_guid=org,
        items=[dict(external_line_id="1", name=name, quantity=1, unit="шт")],
    )
    ident = (await c.procurement.create(need.model_dump(), "test"))["id"]
    body = ReviewInput(
        external_order_guid=uuid4(),
        supplier_id=sid,
        organization_guid=org,
        lines=[
            dict(
                terms,
                external_line_id="1",
                offer_id=oid,
                price_quantity=1,
                price_unit="шт",
                currency="RUB",
                old_price=510,
                price_basis="price_with_vat",
            )
        ],
    ).model_dump()
    confirmed, pending = [await c.onec.review(body, "test") for _ in range(2)]

    async def confirm(review):
        return await c.onec.confirm_review(review["id"], review["hash"], "test")

    async def allocate(matched):
        (candidate,) = matched["items"][0]["candidates"]
        selection = dict(candidate_id=candidate["id"], quantity=Decimal(1), excess_confirmed=False)
        return await c.procurement.allocate(ident, matched["revision"], [selection], "test")

    assert (await confirm(confirmed))["status"] == "confirmed"
    matched = await c.procurement.match(ident, "test")
    await conn.execute(
        update(suppliers).where(suppliers.c.id == sid).values(archived_at=func.now())
    )
    with pytest.raises(Conflict):
        await allocate(matched)
    with pytest.raises(Conflict):
        await c.onec.review(body, "test")
    with pytest.raises(Conflict):
        await confirm(pending)
    assert (await confirm(confirmed))["status"] == "confirmed"
    assert not (await c.procurement.match(ident, "test"))["items"][0]["candidates"]
    await conn.execute(update(suppliers).where(suppliers.c.id == sid).values(archived_at=None))
    draft = await allocate(await c.procurement.match(ident, "test"))
    await conn.execute(update(products).where(products.c.id == pid).values(archived_at=func.now()))
    with pytest.raises(Conflict):
        await c.procurement.preview(ident, draft["revision"], {}, "test")
    with pytest.raises(Conflict):
        await confirm(pending)
    with pytest.raises(Conflict):
        await c.onec.review(body, "test")
    await conn.execute(update(products).where(products.c.id == pid).values(archived_at=None))
    assert (await confirm(pending))["status"] == "confirmed"


@postgres
async def test_only_active_offers_feed_characteristics(db):
    _, conn = db
    sid = await _add(conn, suppliers, slug=uuid4().hex, name="Завод")
    series = await _series(conn, sid, "vi-xlsx")
    pid = await _add(conn, products, identity_key=uuid4().hex, name="Задвижка", attributes={})
    oid = UUID(await _offer(conn, series, pid, 260))
    await conn.execute(
        update(observations)
        .where(observations.c.offer_id == oid)
        .values(original_payload={"param": [{"name": "Материал", "value": "сталь"}]})
    )

    async def verify(active):
        expected = [pid] if active else []
        assert list(await inputs(conn, [pid])) == expected
        assert await next_products(conn, None, 10, sid) == expected
        assert list(await read_sources(conn, dict(ids=[pid], fields=file_fields()))) == expected
        assert (await select_batch(conn, dict(source=series[1]), None))[1] == expected

    # Совпадения кода при неизвестных ИНН и КПП недостаточно для исключения.
    await verify(True)
    await conn.execute(
        update(suppliers).where(suppliers.c.id == sid).values(archived_at=func.now())
    )
    await verify(False)
    await conn.execute(update(suppliers).where(suppliers.c.id == sid).values(archived_at=None))
    await conn.execute(
        update(offers).where(offers.c.id == oid).values(is_available_in_source=False)
    )
    await verify(False)
    await conn.execute(update(offers).where(offers.c.id == oid).values(is_available_in_source=True))
    await verify(True)
    await conn.execute(
        update(suppliers).where(suppliers.c.id == sid).values(inn="7722753969", kpp="772301001")
    )
    await verify(False)
    await conn.execute(update(sources).where(sources.c.id == series[1]).values(code="main"))
    await verify(True)

    # Эталон от выбывшего продавца не блокирует обработку действующего предложения.
    async def reference(seller, code):
        attrs = dict(
            characteristics=[dict(name="Материал", value="сталь")],
            characteristic_provenance=dict(
                authoritative=True, reference_group=[str(seller), str(code)]
            ),
        )
        await conn.execute(update(products).where(products.c.id == pid).values(attributes=attrs))
        return await next_products(conn, None, 10, sid)

    assert await reference(sid, oid) == [pid]
    assert await reference(uuid4(), uuid4()) == [pid]


@postgres
async def test_quote_rechecked_between_enqueue_and_worker(db):
    c, conn = db
    sid = await _add(conn, suppliers, slug=uuid4().hex, name="Каталог")
    series = await _series(conn, sid)
    src = series[1]
    await conn.execute(
        update(sources)
        .where(sources.c.id == src)
        .values(kind="openapi", adapter=ADAPTER, enabled=True, url=BASE)
    )
    pid = await _add(conn, products, identity_key=uuid4().hex, name="Фланец", attributes={})
    oid = UUID(await _offer(conn, series, pid, 260))
    await conn.execute(
        update(offers).where(offers.c.id == oid).values(source_item_key="250", sku="250")
    )
    assert await c.offer_prices.sku(src, oid) == "250"
    assert await c.jobs.enqueue(src, "test", offer_id=oid)
    await conn.execute(
        update(suppliers).where(suppliers.c.id == sid).values(archived_at=func.now())
    )
    with pytest.raises(Conflict):
        await c.jobs.enqueue(src, "test", offer_id=oid)
    with pytest.raises(Conflict):
        await c.offer_prices.sku(src, oid)
