# tests/test_ldrf_identity_postgres.py
"""Публикация контрольных JSON на отдельной PostgreSQL без обращений к поставщику."""

import json
import os
from decimal import Decimal
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update

from app.domain.catalog_characteristics_extractor import catalog_row, prepare
from app.domain.source_schedule import MOSCOW_TIMEZONE
from app.infrastructure.database.active_offers import active_offer, offer_tables
from app.infrastructure.database.enrichment_inputs import inputs
from app.infrastructure.database.imports import Publisher
from app.infrastructure.database.ldrf_registration import register
from app.infrastructure.database.schema import (
    enrichment_items,
    jobs,
    observations,
    offers,
    price_lists,
    products,
    sources,
    suppliers,
    versions,
)
from tests.test_active_catalog import _add, _offer, _series
from tests.test_fiztech_postgres import db as db
from tests.test_ldrf_identity import CODE, PARAMS, TITLE

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная PostgreSQL procurement_quality"
)

ELBOW = "LD.65.512.15"
NAME = "Угольник DN15 ВР/ВР латунь"
WEST = dict(warehouseId=1, warehouseName="Челябинск", availableQuantity=12)
EAST = dict(warehouseId=2, warehouseName="Москва", availableQuantity=15)


def product(key, article, name, stocks, properties):
    return dict(
        id=key,
        productSku=article,
        name=name,
        price="10",
        prices=[
            dict(priceType="retail", priceTypeName="РРЦ", priceTypeNameShort="РРЦ", price="10")
        ],
        properties=properties,
        warehouseStocks=stocks,
    )


async def incumbent(conn, seller, name, article, pid=None, params=None):
    sid = await _add(conn, suppliers, name=seller, slug=uuid4().hex)
    series = await _series(conn, sid)
    pid = pid or await _add(conn, products, name=name, identity_key=uuid4().hex, attributes={})
    oid = UUID(await _offer(conn, series, pid, 15, article=article))
    await conn.execute(
        update(offers).where(offers.c.id == oid).values(original_name=name, original_brand="LD")
    )
    if params:
        await conn.execute(
            update(observations)
            .where(observations.c.offer_id == oid)
            .values(original_payload={"param": params})
        )
    return pid, oid


async def publish(conn, app, source, path, rows, previous):
    from app.infrastructure.sources.ldrf import parse_snapshot

    path.write_text(json.dumps({"products": rows}, ensure_ascii=False), encoding="utf-8")
    parsed = parse_snapshot(path)
    jid = await _add(
        conn, jobs, source_id=source["id"], kind="refresh", status="succeeded", actor="test"
    )
    if previous:
        await conn.execute(
            update(price_lists).where(price_lists.c.id == previous).values(is_current=False)
        )
    price = await _add(
        conn,
        price_lists,
        job_id=jid,
        source_id=source["id"],
        sha256=sha256(path.read_bytes()).hexdigest(),
        filename=path.name,
        origin="website",
        size=path.stat().st_size,
        is_current=True,
        received_at=func.now(),
        parser_version=parsed.parser_version,
        summary={},
    )
    try:
        result = await Publisher(20, app.identity).publish(conn, source, parsed, price, previous)
    finally:
        if close := getattr(parsed.rows, "close", None):
            close()
    assert result["reassigned_offers"] == 0 and result["merged_products"] == 0
    return price


async def test_first_stock_schedules_extraction_once_and_preserves_it_on_repricing(db, tmp_path):
    app, conn = db
    app.catalog_enrichment.models = None  # Контрольный заголовок разбирается локально.
    await conn.execute(
        update(jobs)
        .where(jobs.c.kind.in_(["catalog_enrich", "spec_pricing"]))
        .values(status="succeeded")
    )
    record = await register(app.jobs, MOSCOW_TIMEZONE, start=False)
    src = (
        (await conn.execute(select(sources).where(sources.c.id == record["source_id"])))
        .mappings()
        .one()
    )
    previous = extracted = expected = None
    prior_facts = None
    for step, stocks in enumerate(([], [], [WEST], [EAST], [], [WEST])):
        row = product(100, CODE, TITLE, stocks, PARAMS)
        row["price"] = row["prices"][0]["price"] = str(10 + step)
        previous = await publish(conn, app, src, tmp_path / f"stock-{step}.json", [row], previous)
        offer = (await conn.execute(select(offers).where(offers.c.source_id == src["id"]))).one()
        expected = expected or (offer.id, offer.product_id)
        assert expected == (offer.id, offer.product_id)
        assert offer.is_available_in_source is bool(stocks)
        payload = await conn.scalar(
            select(observations.c.original_payload).where(observations.c.price_list_id == previous)
        )
        if step >= 2:
            assert payload["_identity"] == prior_facts
        prior_facts = payload["_identity"]
        statuses = list(
            await conn.scalars(
                select(enrichment_items.c.status).where(
                    enrichment_items.c.product_id == offer.product_id
                )
            )
        )
        if step < 2:
            assert statuses == [] and offer.characteristic_extraction is None
        elif step == 2:
            assert statuses == ["pending"]
            assert await app.catalog_enrichment.step()
            extracted = await conn.scalar(
                select(offers.c.characteristic_extraction).where(offers.c.id == offer.id)
            )
            assert extracted["facts"] and extracted["evidence_mode"] == "rules"
        else:
            assert statuses == ["enriched"]
            assert offer.characteristic_extraction == extracted


async def test_joint_elbow_and_isolated_bore_across_revisions(db, tmp_path):
    app, conn = db
    pid, pride = await incumbent(
        conn, "ЛД ПРАЙД", NAME, ELBOW, params=[dict(name="Материал корпуса", value="Латунь")]
    )
    _, santech = await incumbent(conn, "Сантехкомплект", NAME + " " + ELBOW, "A-12", pid)
    different, _ = await incumbent(
        conn,
        "Дистрибьютор",
        "Кран шаровой КШЦФР",
        CODE,
        params=[dict(name="Ду", value="150/100")],
    )
    record = await register(app.jobs, MOSCOW_TIMEZONE, start=False)
    src = (
        (await conn.execute(select(sources).where(sources.c.id == record["source_id"])))
        .mappings()
        .one()
    )
    previous = None
    expected = None
    for step, stocks in enumerate(
        ([WEST, EAST], [dict(EAST, availableQuantity=17)], [], [WEST], None, [EAST])
    ):
        rows = [
            product(
                100,
                CODE,
                TITLE,
                [WEST],
                [
                    *PARAMS,
                    dict(name="Номинальный диаметр, DN", value="150"),
                    dict(name="Номинальное давление, МПа", value="2,5"),
                ],
            ),
            product(102, "LD.65.511.28", "Угольник DN28", [], []),
        ]
        if stocks is not None:
            rows.append(
                product(
                    101,
                    ELBOW,
                    'Угол 90 гр LD Pride DN15 (1/2") ВР/ВР латунь',
                    stocks,
                    [
                        dict(name="Номинальный диаметр, DN", value="15"),
                        dict(name="Тип резьбы", value="Внутренняя"),
                        dict(name="Материал корпуса", value="Латунь ЛС59-1"),
                    ],
                )
            )
        previous = await publish(conn, app, src, tmp_path / f"ld-{step}.json", rows, previous)
        bindings = {
            r.supplier_article: (r.id, r.product_id)
            for r in await conn.execute(select(offers).where(offers.c.source_id == src["id"]))
        }
        assert len(bindings) == 3
        expected = expected or bindings
        assert expected == bindings
        elbow, owner = bindings[ELBOW]
        assert owner == pid
        control, isolated = bindings[CODE]
        assert isolated != different
        active = set(
            await conn.scalars(
                select(offers.c.id)
                .select_from(offer_tables())
                .where(
                    active_offer(),
                    offers.c.product_id.in_([pid, isolated, bindings["LD.65.511.28"][1]]),
                )
            )
        )
        assert active == {control, pride, santech} | ({elbow} if stocks else set())
        if stocks is not None:
            terms = await conn.scalar(
                select(versions.c.source_terms)
                .join_from(versions, offers, versions.c.id == offers.c.current_version_id)
                .where(offers.c.id == elbow)
            )
            assert {
                int(s["warehouseId"]): Decimal(str(s["availableQuantity"]))
                for s in terms["warehouseStocks"]
            } == {s["warehouseId"]: Decimal(s["availableQuantity"]) for s in stocks}
        entry = (await inputs(conn, [isolated], offer_ids=[control]))[control]
        attrs = await conn.scalar(select(products.c.attributes).where(products.c.id == isolated))
        assert any(
            f["name"] == "Первый условный проход" and f["value"] == "150"
            for f in attrs["characteristics"]
        )
        result = prepare(catalog_row(0, entry["fields"]), entry, "shared-vlm")
        assert (
            result
            and {f["name"]: f["value"] for f in result["facts"]}["Условный проход"] == "150/125"
        )


async def test_repeated_codes_and_valve_editions_keep_independent_products(db, tmp_path):
    app, conn = db
    pid, _ = await incumbent(conn, "ЛД ПРАЙД", NAME, ELBOW)
    record = await register(app.jobs, MOSCOW_TIMEZONE, start=False)
    src = (
        (await conn.execute(select(sources).where(sources.c.id == record["source_id"])))
        .mappings()
        .one()
    )
    twins = [product(i, ELBOW, NAME, [WEST], []) for i in (101, 102)]
    valves = [
        product(110 + i, "LD 47.122.2.50.M02" + variant, "Кран шаровой LD Pride", [WEST], [])
        for i, variant in enumerate(("", " GAS", " W/R"))
    ]
    previous = None
    expected = None
    for step, rows in enumerate((twins + valves, twins[:1] + valves, valves + twins[::-1])):
        previous = await publish(conn, app, src, tmp_path / f"twins-{step}.json", rows, previous)
        bindings = set(
            await conn.execute(
                select(offers.c.id, offers.c.product_id).where(offers.c.source_id == src["id"])
            )
        )
        expected = expected or bindings
        assert bindings == expected
        assert len({owner for _, owner in bindings} | {pid}) == 6
        payloads = await conn.scalars(
            select(observations.c.original_payload).where(
                observations.c.price_list_id == previous, observations.c.is_primary
            )
        )
        reasons = [
            row["_identity"]["_ldrf_reason"] for row in payloads if row["productSku"] == ELBOW
        ]
        assert reasons == ["duplicate_product_sku"] * (1 if step == 1 else 2)
