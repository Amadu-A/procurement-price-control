# tests/test_cnp_enrichment.py
"""ЗИП и оборудование CNP не попадают в VLM, в том числе через общую карточку."""

import json
import os
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update

from app.application.catalog_enrichment import CatalogEnrichment
from app.infrastructure.database.enrichment_inputs import inputs, next_products
from app.infrastructure.database.enrichment_jobs import (
    EnrichmentJobs,
    enqueue_cards,
    enqueue_observations,
    enqueue_selective,
    schedule,
)
from app.infrastructure.database.schema import (
    jobs,
    offers,
    operations,
    products,
    sources,
    suppliers,
)
from tests.test_active_catalog import _add, _offer, _series
from tests.test_fiztech_postgres import db as db


@pytest.mark.skipif(not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна изолированная база")
async def test_cnp_never_reaches_vlm_even_after_replay(db, settings):
    app, conn = db
    await conn.execute(
        update(jobs)
        .where(jobs.c.kind.in_(["catalog_enrich", "spec_pricing"]))
        .values(status="succeeded")
    )
    seller = await _add(conn, suppliers, slug=uuid4().hex, name="Тест CNP")
    products_in_scope = []
    ids = []
    for code in ("cnp_retail_rf_by", "cnp_spares"):
        series = await _series(conn, seller, code)
        await conn.execute(
            update(sources)
            .where(sources.c.id == series[1])
            .values(
                adapter="cnp",
                config={"parser": "cnp", "structured_only": True},
            )
        )
        product = await _add(conn, products, name=code, identity_key=uuid4().hex, attributes={})
        oid = UUID(await _offer(conn, series, product, 88))
        if ids:
            await conn.execute(
                update(offers)
                .where(offers.c.id == oid)
                .values(
                    characteristic_extraction={"stale": True},
                )
            )
        ids.append(oid)
        products_in_scope.append(product)
        await enqueue_selective(conn, series[2])
    await enqueue_cards(conn, products_in_scope)
    await enqueue_observations(conn, products_in_scope)
    assert not await next_products(conn, None, 10, seller)
    assert not await inputs(conn, products_in_scope, offer_ids=ids)
    store = EnrichmentJobs(app.engine, settings)
    model = AsyncMock()
    worker = CatalogEnrichment(store, model, settings)
    assert not await worker.step()
    # Старая очередь и адресный ручной повтор должны повторно проверять допуск.
    await schedule(conn, products_in_scope, True)
    assert await worker.step()
    assert not await worker.step()
    review = await store.review(ids)
    assert await worker.step()
    assert not await worker.step()
    model.extract_catalog.assert_not_awaited()
    details = await conn.scalar(
        select(operations.c.details).where(
            operations.c.job_id == review["job_id"], operations.c.action == "catalog_enrich_batch"
        )
    )
    assert details["sent_by_source"] == {} and details["sent"] == details["requests"] == 0
    assert not await conn.scalar(
        select(offers.c.characteristic_extraction).where(offers.c.id == ids[0])
    )
    assert await conn.scalar(
        select(offers.c.characteristic_extraction).where(offers.c.id == ids[1])
    ) == {"stale": True}

    other = await _add(conn, suppliers, slug=uuid4().hex, name="Другой завод")
    related = await _series(conn, other)
    await conn.execute(
        update(sources).where(sources.c.id == related[1]).values(config={"structured_only": True})
    )
    target = UUID(await _offer(conn, related, products_in_scope[0], 110))
    await conn.execute(
        update(offers).where(offers.c.id == target).values(original_name="Кран латунный")
    )
    assert not await next_products(conn, None, 10, seller)
    assert await next_products(conn, None, 10, other) == [products_in_scope[0]]
    assert list(await inputs(conn, products_in_scope, all_offers=True)) == [target]
    model.extract_catalog.return_value = dict(
        content=json.dumps(dict(items=[dict(row_id=0, characteristics=[])])),
        usage={},
        finish="stop",
    )
    await enqueue_selective(conn, related[2])
    assert await worker.step()
    assert not await worker.step()
    model.extract_catalog.assert_awaited_once()
    [only] = model.extract_catalog.await_args.args[0]
    assert only["catalog_name"] == "Кран латунный"
    details = await conn.scalar(
        select(operations.c.details)
        .where(operations.c.action == "catalog_enrich_batch")
        .order_by(operations.c.id.desc())
        .limit(1)
    )
    assert details["sent_by_source"] == {str(related[1]): 1} and details["requests"] == 1
