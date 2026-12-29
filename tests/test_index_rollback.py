# tests/test_index_rollback.py
"""Предварительная проверка и продолжение адресного восстановления алиаса."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.application.index_rollback import rollback
from app.application.specification_name_matching import SearchUnavailable
from tests.test_index_validation import Catalog, Index


def _service(key, generation):
    catalog, vectors = Catalog([str(key)]), Index([str(key)])
    vectors.alias = "товары"
    vectors.active = "товары_исходная"
    vectors.alias_target = AsyncMock(side_effect=lambda alias: vectors.active)
    vectors.verify_detached = AsyncMock()
    vectors.verify = AsyncMock()
    catalog.index_writer = nullcontext
    catalog.start_build = AsyncMock(return_value={"previous": vectors.active})
    catalog.queue_status = AsyncMock(return_value={"pending": 1})
    catalog.changes = AsyncMock(return_value=[])
    catalog.acknowledge = AsyncMock()

    async def publish(v, target, alias, ident):
        assert v is vectors and alias == vectors.alias and generation == ident
        assert target == f"товары_restore_{generation.hex}"
        confirmed = vectors.active == target
        vectors.active = target
        # При первой смене алиаса потерялось подтверждение.
        return confirmed

    catalog.publish_if_complete = AsyncMock(side_effect=publish)
    jobs = SimpleNamespace(latest_index=AsyncMock(return_value=None))
    return SimpleNamespace(
        vectors=vectors,
        catalog=catalog,
        s=SimpleNamespace(spec_index_batch=10),
        jobs=jobs,
        models=SimpleNamespace(identity=AsyncMock(return_value={"size": 2})),
        batch=AsyncMock(),
        control=AsyncMock(return_value=1),
    )


async def test_preview_replays_but_does_not_publish_or_ack_working_queue():
    gen, key = uuid4(), uuid4()
    service = _service(key, gen)
    first, newer = [(key, uuid4())], [(key, uuid4())]
    service.catalog.changes.side_effect = [first, newer, [], []]
    result = await rollback(service, gen, service.vectors.active)
    assert not result["published"] and result["replayed"] == 2 and result["verified"] == 1
    assert service.vectors.verify_detached.await_count == 2
    assert all(call.kwargs["confirm"] for call in service.batch.await_args_list)
    assert [call.args for call in service.catalog.acknowledge.await_args_list] == [
        (first, gen),
        (newer, gen),
    ]
    service.catalog.publish_if_complete.assert_not_awaited()


async def test_rollback_resumes_after_uncertain_alias_change():
    gen, key = uuid4(), uuid4()
    service = _service(key, gen)
    old = service.vectors.active
    result = await rollback(service, gen, old, publish=True)
    assert result["published"] and result["post"] == result["indexed"] == 1
    assert service.catalog.publish_if_complete.await_count == 2
    assert service.vectors.active == result["target"]
    # Продолжение после перезапуска, когда целевая коллекция уже используется.
    service.vectors.verify_detached.reset_mock()
    await rollback(service, gen, old, publish=True)
    service.vectors.verify_detached.assert_not_awaited()


async def test_reject_competing_jobs_wrong_target_and_failed_write():
    gen, key = uuid4(), uuid4()
    service = _service(key, gen)
    old = service.vectors.active
    service.jobs.latest_index.return_value = {"id": uuid4()}
    with pytest.raises(SearchUnavailable):
        await rollback(service, gen, old, publish=True)
    service.jobs.latest_index.return_value = None
    with pytest.raises(SearchUnavailable):
        await rollback(service, gen, "товары_другая", publish=True)
    service.vectors.verify_detached.assert_not_awaited()
    service.catalog.changes.return_value = [(key, uuid4())]
    service.batch.side_effect = SearchUnavailable("Ошибка доставки")
    with pytest.raises(SearchUnavailable, match="доставки"):
        await rollback(service, gen, old, publish=True)
    service.catalog.acknowledge.assert_not_awaited()
    service.catalog.publish_if_complete.assert_not_awaited()
