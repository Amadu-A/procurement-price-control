# tests/test_index_validation.py
"""Сверка страниц и подтверждение доставки без обращения к Embedding."""

import os
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, insert, select, update

from app.application.index_validation import validate_page, validate_written
from app.application.specification_name_matching import SearchUnavailable
from app.domain.catalog import fingerprint
from app.infrastructure.database.schema import index_changes, products
from app.infrastructure.specification_search import ProductVectors
from tests.test_fiztech_postgres import db as db


def _id(number):
    return str(UUID(int=number))


def _payload(key):
    card = dict(product_id=key, name="Кран", mpn=None, articles=[key], names=["Кран Ду 40"])
    return dict(card, fingerprint=fingerprint(card))


def _point(key):
    return dict(id=key, payload=_payload(key), vector=[1.0, -0.5])


class Catalog:
    def __init__(self, keys):
        self.keys = sorted(keys)
        self.pending = set()
        self.requests = []
        self.checked = []

    async def page(self, cursor, limit):
        return [key for key in self.keys if cursor is None or key > cursor][:limit]

    async def cards(self, ids):
        self.checked.extend(sorted(ids))
        return {key: _payload(key) for key in ids}

    async def dirty(self, ids, generation):
        self.requests.append((ids, generation))
        return ids & self.pending


class Index(ProductVectors):
    def __init__(self, keys):
        self.points = {k: _point(k) for k in sorted(keys)}
        self.calls = []

    async def call(self, method, path, body=None):
        assert method == "POST" and body["with_vector"] and body["with_payload"]
        self.calls.append(body)
        if path.endswith("/scroll"):
            keys = [k for k in self.points if k >= body.get("offset", "")]
            size = body["limit"]
            return dict(
                points=[self.points[k] for k in keys[:size]],
                next_page_offset=keys[size] if len(keys) > size else None,
            )
        return [p for k, p in self.points.items() if k in body["ids"]]


async def _all(db, index, name, generation, size):
    cursor, checked = None, 0
    while True:
        after, count = await validate_page(db, index, name, generation, 2, cursor, size)
        checked += count
        if after is None:
            return checked
        assert cursor is None or after > cursor
        cursor = after


async def test_common_cursor_handles_different_pages_and_deletes():
    ids = list(map(_id, range(1, 10)))
    db = Catalog(ids)
    index = Index([_id(0), *ids[:2], *ids[5:], _id(12)])
    build = uuid4()
    db.pending = {_id(0), *ids[2:5], _id(12)}
    assert await _all(db, index, "тест", build, 2) == 6
    assert db.checked == ids
    assert set.union(*(keys for keys, _ in db.requests)) == db.pending
    assert all(generation == build for _, generation in db.requests)
    assert "offset" not in index.calls[0] and index.calls[1]["offset"] == _id(2)


async def test_wrong_id_with_unchanged_count():
    missing, extra = _id(1), _id(3)
    db = Catalog([missing, _id(2)])
    index = Index([_id(2), extra])
    with pytest.raises(SearchUnavailable) as error:
        await _all(db, index, "тест", uuid4(), 2)
    assert missing in str(error.value) and extra in str(error.value)
    db.pending.add(missing)
    with pytest.raises(SearchUnavailable, match=extra):
        await _all(db, index, "тест", uuid4(), 2)


@pytest.mark.parametrize(
    "value",
    [[], [0.0, 0], [1, False], [None, 0], [1], [1, "2"], [float("inf"), 0], [0, float("nan")]],
)
async def test_reject_invalid_vector_without_dirty_confirmation(value):
    key = _id(3)
    index = Index([key])
    index.points[key]["vector"] = value
    with pytest.raises(SearchUnavailable, match=key):
        await _all(Catalog([key]), index, "тест", uuid4(), 1)
    with pytest.raises(SearchUnavailable, match=key):
        await validate_written(index, "тест", [key], [_payload(key)], 2)


@pytest.mark.parametrize(
    ("field", "value"),
    [("product_id", _id(2)), ("fingerprint", "иной"), ("name", "чужое имя"), ("articles", [])],
)
async def test_payload_and_fingerprint_are_both_checked(field, value):
    key = _id(1)
    index = Index([key])
    index.points[key]["payload"][field] = value
    with pytest.raises(SearchUnavailable, match=key):
        await _all(Catalog([key]), index, "тест", uuid4(), 1)


async def test_written_validates_deletes_and_no_missing_ids():
    key, deleted = _id(1), _id(2)
    index = Index([key, deleted])
    with pytest.raises(SearchUnavailable, match=deleted):
        await validate_written(index, "тест", [key, deleted], [_payload(key)], 2)
    del index.points[deleted]
    await validate_written(index, "тест", [key, deleted], [_payload(key)], 2)
    with pytest.raises(SearchUnavailable, match=deleted):
        await validate_written(index, "тест", [deleted], [_payload(deleted)], 2)
    with pytest.raises(SearchUnavailable, match=key):
        await validate_written(index, "тест", [deleted], [_payload(key)], 2)


async def test_duplicate_or_numeric_id_does_not_advance_cursor():
    a, b = _id(1), _id(2)
    index = Index([a, b])
    index.points[b]["id"] = a
    with pytest.raises(SearchUnavailable, match=a):
        await _all(Catalog([a, b]), index, "тест", uuid4(), 3)
    index.points[b]["id"] = 33
    with pytest.raises(SearchUnavailable, match="33"):
        await _all(Catalog([a, b]), index, "тест", uuid4(), 3)


@pytest.mark.skipif(not os.getenv("PPC_TEST_QDRANT_PORT"), reason="Нужен изолированный Qdrant")
async def test_qdrant_inclusive_offset_and_payload(settings):
    port = int(os.environ["PPC_TEST_QDRANT_PORT"])
    index = ProductVectors(settings)
    index.url = f"http://127.0.0.1:{port}"
    name = "test_validation_" + uuid4().hex
    path = "/collections/" + name
    keys = list(map(_id, (0, 1, 2, (1 << 127) - 1, 1 << 127, (1 << 128) - 1)))
    await index.call("PUT", path, dict(vectors=dict(size=2, distance="Cosine")))
    try:
        await index.upsert(name, [_point(key) for key in keys])
        for size in (1, 2, 4):
            db = Catalog(keys)
            assert await _all(db, index, name, uuid4(), size) == len(keys)
            assert db.checked == keys
        await index.remove(name, keys[:1])
        await validate_written(index, name, keys, [_payload(k) for k in keys[1:]], 2)
        with pytest.raises(SearchUnavailable, match=keys[0]):
            await _all(Catalog(keys), index, name, uuid4(), 2)
    finally:
        await index.call("DELETE", path)


@pytest.mark.skipif(
    not os.getenv("PPC_TEST_QDRANT_PORT") or not os.getenv("PPC_TEST_POSTGRES_PORT"),
    reason="Нужны изолированные PostgreSQL и Qdrant",
)
async def test_real_pending_range_and_receipts(db):
    container, conn = db
    catalog, index = container.spec_catalog, container.vectors
    index.url = f"http://127.0.0.1:{int(os.environ['PPC_TEST_QDRANT_PORT'])}"
    build = uuid4()
    name = "test_delivery_" + build.hex
    path = "/collections/" + name
    # Диапазон после данных других сценариев в изолированной тестовой БД.
    last = await conn.scalar(select(products.c.id).order_by(products.c.id.desc()).limit(1))
    cursor = str(last) if last else None
    base = last.int if last else 0
    a, b, late = (UUID(int=base + i) for i in (2, 3, 1))
    keys = [str(x) for x in (a, b, late)]

    async def put(key):
        await conn.execute(
            insert(products).values(
                id=key, name="Штуцер", identity_key=uuid4().hex, attributes={"size": "50"}
            )
        )

    async def deliver():
        versions = (
            await conn.execute(
                select(index_changes.c.product_id, index_changes.c.version).where(
                    index_changes.c.product_id.in_([a, b, late])
                )
            )
        ).all()
        cards = await catalog.cards(keys)
        await index.upsert(
            name, [dict(id=k, vector=[1.0, 0.0], payload=v) for k, v in cards.items()]
        )
        await index.remove(name, sorted(set(keys) - cards.keys()))
        await validate_written(index, name, keys, cards.values(), 2)
        await catalog.acknowledge(versions, generation=build)

    await index.call("PUT", path, dict(vectors=dict(size=2, distance="Cosine")))
    try:
        await put(a)
        await put(b)
        await catalog.start_build(build, name, None)
        await deliver()
        assert await validate_page(catalog, index, name, build, 2, cursor, 5) == (None, 2)
        await conn.execute(update(products).where(products.c.id == a).values(name="Муфта"))
        await conn.execute(
            update(products).where(products.c.id == b).values(archived_at=func.now())
        )
        await put(late)
        assert await index.count(name) == 2
        assert await validate_page(catalog, index, name, build, 2, cursor, 5) == (None, 0)
        await deliver()
        assert not await catalog.dirty(keys, build)
        assert await validate_page(catalog, index, name, build, 2, cursor, 5) == (None, 2)
        await index.remove(name, [str(a)])
        with pytest.raises(SearchUnavailable, match=str(a)):
            await validate_page(catalog, index, name, build, 2, cursor, 5)
    finally:
        await index.call("DELETE", path)
