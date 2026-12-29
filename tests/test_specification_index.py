# tests/test_specification_index.py
"""Инкрементальные изменения, возобновление задания и проверка совместимости Embedding."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.application import product_indexing
from app.application.product_indexing import ProductIndexing
from app.application.specification_name_matching import SearchUnavailable
from app.infrastructure.specification_search import ProductVectors


async def test_fingerprint_changes_archive_and_merge(settings):
    models, catalog = AsyncMock(), AsyncMock()
    models.embed.side_effect = lambda texts: [[1.0, 2.0] for _ in texts]
    vectors = AsyncMock()
    vectors.fingerprints.return_value = {
        "stable": "123",
        "archived": "older",
        "absorbed": "older",
        "merged": "old",
    }
    cards = {
        k: dict(product_id=k, name=k, fingerprint=h)
        for k, h in [("stable", "123"), ("new", "fresh"), ("merged", "updated")]
    }
    catalog.cards.return_value = cards
    catalog.index_writer = MagicMock(side_effect=nullcontext)
    service = ProductIndexing(catalog, None, models, vectors, settings)
    assert (
        await service.batch("staging", ["stable", "archived", "absorbed", "merged", "new"], 2) == 2
    )
    vectors.remove.assert_awaited_once_with("staging", ["archived", "absorbed"])
    assert [p["id"] for p in vectors.upsert.await_args.args[1]] == ["new", "merged"]
    vectors.reset_mock()
    vectors.fingerprints.return_value = {k: v["fingerprint"] for k, v in cards.items()}
    assert not await service.batch("staging", list(cards), 2)
    vectors.upsert.assert_not_awaited()


async def test_restore_checkpoint_and_publish(settings, monkeypatch):
    monkeypatch.setattr(product_indexing, "validate_page", AsyncMock(return_value=(None, 3)))
    catalog, jobs, models = AsyncMock(), AsyncMock(), AsyncMock()
    vectors = AsyncMock()
    vectors.alias = "owned"
    vectors.alias_target.return_value = None
    models.identity.return_value = {"size": 2}
    catalog.totals.return_value = (3, 0)
    catalog.page.side_effect = [["three"], []]
    catalog.changes.return_value = []
    catalog.publish_if_complete.return_value = True
    vectors.count.return_value = 3
    catalog.index_writer = MagicMock(side_effect=nullcontext)
    service = ProductIndexing(catalog, jobs, models, vectors, settings)
    catalog.start_build.return_value = {"previous": None, "pending": 0}
    service.control = AsyncMock(return_value=3)
    service.batch = AsyncMock(return_value=1)
    job = dict(
        id=uuid4(),
        progress={"processed": 2, "embedded": 2, "cursor": "two"},
        parameters={"mode": "full"},
    )
    vectors.alias_target.side_effect = [None, None, None, "owned_" + job["id"].hex]
    await service.execute(job)
    vectors.alias_target.side_effect = None
    assert catalog.page.await_args_list[0].args[0] == "two"
    assert service.batch.await_count == 1
    catalog.publish_if_complete.assert_awaited_once()
    assert jobs.finish.await_args.args[1]["embedded"] == 3
    catalog.page.side_effect = [["three"], []]
    catalog.publish_if_complete.reset_mock()
    job["parameters"] = {"mode": "sample", "limit": 3}
    await service.execute(job)
    catalog.publish_if_complete.assert_not_awaited()
    assert vectors.switch.await_args.args[0] == "owned_sample"


async def test_sample_controls_are_included_once(settings):
    catalog, jobs, models, vectors = AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
    vectors.alias = "test"
    models.identity.return_value = {"size": 2}
    vectors.count.return_value = 2
    catalog.totals.return_value = (3, 0)
    catalog.cards.return_value = {"a": {"name": "Кабель"}}
    catalog.page.side_effect = [["a"], ["b"]]
    catalog.index_writer = MagicMock(side_effect=nullcontext)
    service = ProductIndexing(catalog, jobs, models, vectors, settings)
    service.batch = AsyncMock(return_value=1)
    await service.execute(
        dict(
            id=uuid4(),
            progress={"processed": 0},
            parameters={"mode": "sample", "limit": 2, "sample_ids": ["a"]},
        )
    )
    assert [c.args[1] for c in service.batch.await_args_list] == [["a"], ["b"]]
    assert jobs.finish.await_args.args[1]["processed"] == 2


async def test_qdrant_contract_and_unavailable(settings):
    index = ProductVectors(settings)
    identity = {"size": 2, "model": "model", "preparation": 1, "probe": [1.0, 0.0]}
    index.call = AsyncMock(
        return_value={"config": {"metadata": identity, "params": {"vectors": {"size": 2}}}}
    )
    await index.verify("test", identity)
    with pytest.raises(SearchUnavailable, match="несовместим"):
        await index.verify("test", identity | {"size": 3})
    with pytest.raises(SearchUnavailable):
        await index.verify("test", identity | {"probe": [0.0, 1.0]})
    index.alias_target = AsyncMock(return_value="old")
    await index.switch("active", "new")
    assert index.call.await_args.args[2] == {
        "actions": [
            {"delete_alias": {"alias_name": "active"}},
            {"create_alias": {"collection_name": "new", "alias_name": "active"}},
        ]
    }
    index.current = AsyncMock(side_effect=SearchUnavailable("Qdrant недоступен"))
    catalog = SimpleNamespace(
        queue_status=AsyncMock(
            return_value=dict(pending=0, oldest_id=None, oldest_at=None, age_seconds=0)
        ),
        totals=AsyncMock(return_value=(1, 0)),
    )
    jobs = SimpleNamespace(
        last_index_error=AsyncMock(return_value=None),
        latest_index=AsyncMock(return_value=None),
        last_sync=AsyncMock(return_value=None),
    )
    state = await ProductIndexing(catalog, jobs, AsyncMock(), index, settings).status()
    assert not state["complete"] and "недоступен" in state["state"]


@pytest.mark.parametrize("switched", [False, True])
async def test_sync_keeps_queue_on_incompatibility_or_alias_switch(settings, switched):
    models, catalog, jobs, vectors = AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
    models.identity.return_value = {"size": 128}
    vectors.alias = "active"
    vectors.alias_target.side_effect = ["current", "changed"]
    catalog.totals.return_value = (5500, 100)
    if not switched:
        vectors.verify.side_effect = SearchUnavailable("Несовместимый индекс")
    catalog.index_writer = MagicMock(side_effect=nullcontext)
    service = ProductIndexing(catalog, jobs, models, vectors, settings)
    with pytest.raises(SearchUnavailable):
        await service.execute(dict(id=uuid4(), parameters={"mode": "sync"}, progress={}))
    vectors.verify.assert_awaited_once_with("current", {"size": 128})
    for action in (vectors.ensure, vectors.upsert, vectors.remove, catalog.acknowledge):
        action.assert_not_awaited()
