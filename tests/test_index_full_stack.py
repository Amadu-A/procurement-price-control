# tests/test_index_full_stack.py
"""Полная сборка с настоящими транзакциями PostgreSQL и коллекциями тестового Qdrant."""

import os
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, insert, select, update

from app.application.product_indexing import ProductIndexing, index_text
from app.composition.container import Container
from app.domain.catalog import fingerprint
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.schema import (
    index_builds,
    index_changes,
    index_journal,
    jobs,
    operations,
    outbox,
    products,
)
from app.infrastructure.specification_search import ProductVectors, SharedModels

pytestmark = pytest.mark.skipif(
    not (
        os.getenv("PPC_TEST_POSTGRES_PORT")
        and os.getenv("PPC_TEST_POSTGRES_DB", "").startswith("procurement_quality_")
        and os.getenv("PPC_TEST_QDRANT_PORT")
    ),
    reason="Нужны отдельная пустая база procurement_quality_* с миграциями и тестовый Qdrant",
)


class _Embeddings(SharedModels):
    """Заменён только вызов модели. Пробы, метаданные и их сверка остаются штатными."""

    async def _embeddings(self, texts):
        return [
            [(byte - 127.5) / 128 for byte in sha256(text.encode()).digest()] for text in texts
        ], "test-1"


def _product(ident: UUID) -> dict:
    return dict(id=ident, identity_key=ident.hex, name=f"Клапан {ident.hex}", attributes={})


async def _create(c: Container, ident: UUID, mode: str) -> None:
    options = dict(mode=mode, limit=None)
    await c.spec_jobs.create(
        "operator", "product_index", options, None, fingerprint(options), ident=ident
    )


async def _run(c: Container, ident: UUID, *, seconds: int) -> dict:
    # Нулевой бюджет завершает срез сразу после первого пакета, без ожидания по таймеру.
    settings = c.settings.model_copy(update={"spec_index_slice_seconds": seconds})
    indexing = ProductIndexing(
        c.spec_catalog, c.spec_jobs, _Embeddings(settings), ProductVectors(settings), settings
    )
    job, _ = await c.jobs.claim(ident)
    await indexing.execute(job)
    return await c.spec_jobs.get(ident, "operator", "product_index")


async def _cleanup(c: Container, ids: list[UUID], job_ids: list[UUID], names: set[str]) -> None:
    v = c.vectors
    try:
        if await v.alias_target(v.alias) in names:
            await v.call(
                "POST",
                "/collections/aliases",
                {"actions": [{"delete_alias": {"alias_name": v.alias}}]},
            )
        for name in names:
            if (await v.call("GET", f"/collections/{name}/exists"))["exists"]:
                await v.call("DELETE", f"/collections/{name}")
    finally:
        async with c.engine.begin() as conn:
            await conn.execute(delete(products).where(products.c.id.in_(ids)))
            for table in (index_changes, index_journal):
                await conn.execute(delete(table).where(table.c.product_id.in_(ids)))
            for table in (index_builds, outbox, operations):
                await conn.execute(delete(table).where(table.c.job_id.in_(job_ids)))
            await conn.execute(delete(jobs).where(jobs.c.id.in_(job_ids)))


@pytest.fixture(params=["test-1", "previous"], ids=["compatible", "incompatible"])
async def stand(settings, request):
    assert settings.postgres_host == "127.0.0.1" and settings.postgres_user == "procurement_quality"
    settings.postgres_port = int(os.environ["PPC_TEST_POSTGRES_PORT"])
    settings.postgres_db = os.environ["PPC_TEST_POSTGRES_DB"]
    settings.spec_qdrant_url = f"http://127.0.0.1:{int(os.environ['PPC_TEST_QDRANT_PORT'])}"
    settings.spec_index_alias = "qa_full_" + uuid4().hex
    settings.spec_index_batch = settings.spec_embedding_batch = 2
    c = Container(settings)
    ids = sorted(uuid4() for _ in range(6))
    build, sync = uuid4(), uuid4()
    old = c.vectors.alias + "_" + uuid4().hex
    target = c.vectors.alias + "_" + build.hex
    try:
        async with c.engine.connect() as conn:
            assert await conn.scalar(select(func.current_database())) == settings.postgres_db
            for table in (products, index_changes, index_journal, index_builds):
                assert not await conn.scalar(select(select(table).exists())), table.name
            assert not await conn.scalar(select(jobs.c.id).where(jobs.c.kind == "product_index"))
        assert await c.vectors.alias_target(c.vectors.alias) is None
        for name in (old, target):
            assert not (await c.vectors.call("GET", f"/collections/{name}/exists"))["exists"]
        try:
            identity = await _Embeddings(settings).identity()
            identity["model_revision"] = request.param
            await c.vectors.ensure(old, identity)
            await c.vectors.switch(c.vectors.alias, old, expected=None)
            async with c.engine.begin() as conn:
                await conn.execute(insert(products), [_product(i) for i in ids[1:]])
            yield c, ids, build, sync, old, target, request.param == "test-1"
        finally:
            await _cleanup(c, ids, [build, sync], {old, target})
    finally:
        await c.engine.dispose()


async def test_resume_full_verify_switch_verify_and_sync(stand):
    c, ids, build, sync, old, target, compatible = stand
    v = c.vectors
    late, changed, archived = ids[:3]
    await _create(c, build, "full")
    with pytest.raises(Conflict):
        await _create(c, sync, "full")
    first = await _run(c, build, seconds=0)
    assert first["status"] == "queued"
    assert first["progress"]["phase"] == "scan"
    assert first["progress"]["collection"] == target
    assert first["progress"]["processed"] == 2
    assert await v.alias_target(v.alias) == old
    assert await v.count(target) == 2

    # Все три изменения находятся до сохранённого курсора или на нём.
    async with c.engine.begin() as conn:
        await conn.execute(insert(products).values(**_product(late)))
        await conn.execute(
            update(products).where(products.c.id == changed).values(name="Кран Ду15")
        )
        await conn.execute(
            update(products).where(products.c.id == archived).values(archived_at=func.now())
        )
    result = await _run(c, build, seconds=60)
    assert result["status"] == "succeeded", result["progress"]
    assert result["progress"]["collection"] == target
    assert result["progress"]["phase"] == "done"
    assert result["progress"]["verified"] == result["progress"]["post_verified"] == 5
    assert await v.alias_target(v.alias) == target
    assert await v.count(target) == 5
    if not compatible:
        assert await v.count(old) == 0
    async with c.engine.connect() as conn:
        state = (
            await conn.execute(select(index_builds).where(index_builds.c.job_id == build))
        ).one()
        assert state.target == target and state.previous == old and state.published_at
    assert not await c.spec_catalog.changes(1, build)
    assert not await c.spec_catalog.changes(1)
    keys = list(map(str, ids))
    cards = await c.spec_catalog.cards(keys)
    assert set(cards) == set(keys) - {str(archived)}
    assert await v.fingerprints(target, keys) == {
        k: card["fingerprint"] for k, card in cards.items()
    }
    query = await _Embeddings(c.settings).embed([index_text(cards[str(changed)])])
    assert (await v.search(v.alias, query, 1))[0][0][0] == str(changed)

    async with c.engine.begin() as conn:
        await conn.execute(
            update(products).where(products.c.id == changed).values(name="Кран Ду25")
        )
        await conn.execute(
            update(products).where(products.c.id == archived).values(archived_at=None)
        )
    assert (await c.spec_catalog.queue_status())["pending"] > 0
    await _create(c, sync, "sync")
    assert (await _run(c, sync, seconds=60))["status"] == "succeeded"
    assert await v.alias_target(v.alias) == target
    assert not await c.spec_catalog.changes(1)
    payloads = {k: row["payload"] for k, row in (await v.read_points(target, keys)).items()}
    assert payloads[str(changed)]["name"] == "Кран Ду25"
    assert set(payloads) == set(keys)
    assert payloads == await c.spec_catalog.cards(keys)
