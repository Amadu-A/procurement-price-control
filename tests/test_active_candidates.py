# tests/test_active_candidates.py
"""Ограничения поисковых каналов применяются к действующим карточкам."""

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert, update

from app.application.specification_name_matching import SpecificationNames
from app.infrastructure.database.schema import offers, products, suppliers
from app.infrastructure.specification_search import ProductVectors
from tests.test_active_catalog import _add, _offer, _series
from tests.test_fiztech_postgres import db as db
from tests.test_postgres import unpriced_offers

postgres = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная PostgreSQL"
)


async def test_refill_only_incomplete_rows_and_keep_scores():
    settings = SimpleNamespace(spec_top_k=2, spec_qdrant_url="", spec_index_alias="test")
    vectors = ProductVectors(settings)
    a, b, c, old, gone = (str(UUID(int=n)) for n in range(1, 6))

    def page(*ids):
        return {"points": [{"id": pid, "score": score} for pid, score in ids]}

    vectors.call = AsyncMock(
        side_effect=[
            [page((a, 0.9), (b, 0.8)), page((old, 0.95), (c, 0.8))],
            [page((c, 0.8), (gone, 0.7), (a, 0.6), (b, 0.5))],
        ]
    )
    catalog = SimpleNamespace(
        cards=AsyncMock(side_effect=lambda ids, structured: {k: {} for k in ids & {a, b, c}})
    )
    service = SpecificationNames(None, vectors, catalog, settings)
    ranked = [[], []]
    await service._active_vectors("test", [[1], [2]], {}, ranked)
    assert ranked == [[(a, 0.9), (b, 0.8)], [(c, 0.8), (a, 0.6)]]
    assert vectors.call.await_args.args[-1]["searches"] == [
        {"query": [2], "offset": 2, "limit": 4, "with_payload": False}
    ]
    assert catalog.cards.await_args.args[0] == {gone}


@pytest.mark.parametrize("repeat", [False, True])
async def test_refill_stops_at_end_of_results_or_repeated_page(repeat):
    results = [[("a", 0.9), ("b", 0.8)]]
    second = [results[0] * 2] if repeat else [[]]
    index = SimpleNamespace(search=AsyncMock(side_effect=[results, second]))
    catalog = SimpleNamespace(cards=AsyncMock(return_value={}))
    service = SpecificationNames(None, index, catalog, SimpleNamespace(spec_top_k=2))
    ranked = [[]]
    await service._active_vectors("test", [[1]], {}, ranked)
    assert ranked == [[]] and index.search.await_count == 2


async def _products(conn, count, code):
    ids = sorted(uuid4() for _ in range(count))
    await conn.execute(
        insert(products),
        [dict(id=pid, name=f"Клапан {code}", identity_key=pid.hex, attributes={}) for pid in ids],
    )
    await unpriced_offers(conn, ids)
    await conn.execute(
        update(offers).where(offers.c.product_id.in_(ids[:-1])).values(is_available_in_source=False)
    )
    return ids


@postgres
async def test_active_articles_and_names_precede_all_sql_limits(db):
    c, conn = db
    tag = "qa1" + uuid4().hex[:12]
    ids = await _products(conn, 60, tag)
    expected = [str(ids[-1])]
    old_code = "retired" + tag
    seller = await _add(
        conn, suppliers, name="ВИ", slug=uuid4().hex, inn="7722753969", kpp="772301001"
    )
    series = await _series(conn, seller, "vi-xlsx")
    old = await _offer(conn, series, ids[-1], 500, article=old_code)
    await conn.execute(update(products).where(products.c.id.in_(ids)).values(mpn="mpn" + tag))
    catalog = c.spec_catalog
    assert await catalog.article_titles({tag}) == {tag: set(expected)}
    assert await catalog.articles({"mpn" + tag, old_code}) == {"mpn" + tag: set(expected)}
    standard = dict(anchors=[tag], hints=[], facts=[])
    profile = dict(standard, code=tag, profile=True)
    strategy = dict(
        standard,
        signals={"type": dict(pattern=tag, properties=[], weight=1)},
        groups=[["type"]],
    )
    plans = {"words": ([], standard), "profile": ([], profile), "expanded": ([], strategy)}
    assert await catalog.additional_candidates(plans) == {k: expected for k in plans}
    cards = await catalog.cards(ids, structured=True)
    assert list(cards) == expected
    [fact] = cards[expected[0]]["offer_facts"]
    assert fact["id"] != old and not fact["article"]
    data, _ = await catalog.commercial(ids)
    [offer] = data[expected[0]]
    assert str(offer["offer_id"]) == fact["id"] and offer["price_status"] == "on_request"
    assert len(await catalog.cards(ids)) == len(ids)


@postgres
@pytest.mark.skipif(not os.getenv("PPC_TEST_QDRANT_PORT"), reason="Нужен отдельный Qdrant")
async def test_live_qdrant_old_points_and_reappearing_product(db):
    c, conn = db
    ids = await _products(conn, 30, uuid4().hex)
    await conn.execute(
        update(offers).where(offers.c.product_id.in_(ids[15:])).values(is_available_in_source=True)
    )
    vectors = c.vectors
    vectors.url = f"http://127.0.0.1:{int(os.environ['PPC_TEST_QDRANT_PORT'])}"
    name = "test_active_" + uuid4().hex
    await vectors.ensure(name, dict(size=2, model="test", preparation="test", probe=[1, 0]))
    try:
        await vectors.upsert(
            name, [dict(id=str(pid), vector=[1.0, i / 30]) for i, pid in enumerate(ids)]
        )
        service = SpecificationNames(None, vectors, c.spec_catalog, SimpleNamespace(spec_top_k=15))

        async def read():
            ranked = [[]]
            await service._active_vectors(name, [[1.0, 0.0]], {}, ranked)
            return [UUID(pid) for pid, _ in ranked[0]]

        raw = await vectors.search(name, [[1.0, 0.0]], 15)
        assert [UUID(pid) for pid, _ in raw[0]] == ids[:15]
        assert await read() == ids[15:]
        await conn.execute(
            update(offers).where(offers.c.product_id == ids[0]).values(is_available_in_source=True)
        )
        assert await read() == [ids[0], *ids[15:-1]]
        assert await vectors.count(name) == len(ids)
    finally:
        await vectors.call("DELETE", f"/collections/{name}")
