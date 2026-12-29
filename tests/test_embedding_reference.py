# tests/test_embedding_reference.py
"""Версия контроля Embedding, смена модели и переход без замены эталона."""

import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application.specification_name_matching import SearchUnavailable
from app.infrastructure import embedding_reference as reference
from app.infrastructure import specification_search as search
from app.infrastructure.term_index import FORMAT, TermIndex


def vectors(delta=0.0, count=4):
    return [[0.6, *([0.0] * 63), 0.8, delta if i == count - 1 else 0] for i in range(count)]


def info(saved):
    return dict(config=dict(metadata=saved, params=dict(vectors=dict(size=66, distance="Cosine"))))


def response(batch, **kwargs):
    rows = [dict(index=i, embedding=v) for i, v in enumerate(batch)]
    return dict(data=rows[::-1], **kwargs)


@pytest.fixture
def client(settings, monkeypatch):
    models = search.SharedModels(settings)
    request = AsyncMock(return_value=response(vectors(), model=settings.spec_embedding_model))
    monkeypatch.setattr(search, "request", request)
    return models, request


async def test_fixed_probes_and_numeric_noise_use_complete_vectors_without_catalog(client):
    models, request = client
    collection = search.ProductVectors(models.s)
    old = await models.identity()
    assert request.await_args.kwargs["payload"]["input"] == list(reference.PROBES)
    assert old["control_version"] == 2 and old["probe"] == vectors()[0][:64]
    collection.call = AsyncMock(return_value=info(old))
    request.return_value = response(vectors(0.001))
    result = await collection.verify("collection", await models.identity())
    assert result["checked"] == 4 and result["minimum"] > 0.999
    collection.call.assert_awaited_once_with("GET", "/collections/collection")
    request.return_value = response(vectors(0.025))
    with pytest.raises(SearchUnavailable, match="Численное"):
        await collection.verify("collection", await models.identity())


@pytest.mark.parametrize(
    ("field", "value", "detail"),
    [
        ("model_revision", "different", "ревизии"),
        ("model", "different", "модели"),
        ("preparation", FORMAT, "формату"),
        ("size", 128, "размерности"),
        ("control_texts", "different", "контрольных"),
        ("control_version", 17, "контрольных"),
        ("controls", "!!!", "контрольных"),
    ],
)
async def test_changed_contract_or_corrupt_reference_fails_closed(client, field, value, detail):
    models, _ = client
    identity = await models.identity()
    collection = search.ProductVectors(models.s)
    collection.call = AsyncMock(return_value=info(identity | {field: value}))
    with pytest.raises(SearchUnavailable, match=detail):
        await collection.verify("collection", identity)


@pytest.mark.parametrize(
    "bad",
    [
        [False, 1],
        [0, 0],
        [1.0, float("inf")],
        [float("nan"), 1.0],
        ["1", 1],
        None,
    ],
)
async def test_bad_vector_never_becomes_a_reference(client, bad):
    models, request = client
    request.return_value = response([bad, *vectors(count=3)])
    with pytest.raises(SearchUnavailable):
        await models.identity()


async def test_model_and_revision_must_not_change_between_requests(client):
    models, request = client
    request.return_value = response(vectors(), model="other")
    with pytest.raises(SearchUnavailable, match="модели"):
        await models.identity()
    request.return_value = response(vectors(), revision="r0")
    source = await models.identity()
    request.return_value = response(vectors(count=2), revision="r1")
    with pytest.raises(SearchUnavailable, match="ревизия"):
        await models.embed_checked(["данные"], source)
    with pytest.raises(SearchUnavailable, match="ревизия"):
        await models.embed(["a", "b"])


async def test_checked_write_never_includes_probe_in_results_and_blocks_drift(client):
    models, request = client
    identity = await models.identity()
    rows = vectors(count=3)
    rows[0] = rows[0][::-1]
    request.return_value = response(rows)
    assert await models.embed_checked(["a", "b"], identity) == rows[:2]
    assert request.await_args.kwargs["payload"]["input"] == ["a", "b", reference.PROBES[0]]
    request.return_value = response(vectors(-1, count=3))
    with pytest.raises(SearchUnavailable, match="Численное"):
        await models.embed_checked(["a", "b"], identity)


async def test_old_matching_prefix_still_requires_full_verification_and_cannot_drift(client):
    models, request = client
    identity = await models.identity()
    index = search.ProductVectors(models.s)
    legacy = {k: identity[k] for k in ("model", "probe", "preparation", "size")}
    initial = copy.deepcopy(legacy)
    index.call = AsyncMock(return_value=info(legacy))
    index.alias_target = AsyncMock(return_value="live")
    index._verify_legacy = AsyncMock(return_value=dict(checked=256))
    assert await index.verify("live", identity) == dict(checked=256)
    index.call.return_value = info(identity)
    await index.verify("isolated", identity)
    index.call.return_value = info(legacy)
    request.return_value = response(vectors(0.002))
    await index.verify("live", await models.identity())
    request.return_value = response(vectors(1))
    with pytest.raises(SearchUnavailable, match="Численное"):
        await index.verify("live", await models.identity())
    index._verify_legacy.assert_awaited_once()
    assert legacy == initial and all(c.args[0] == "GET" for c in index.call.await_args_list)


@pytest.mark.parametrize("drift", [False, True])
async def test_dictionary_uses_own_spellings_and_preserves_old_metadata(client, drift):
    models, request = client
    identity = dict(await models.identity(), preparation=FORMAT, revision=2)
    index = TermIndex(SimpleNamespace(engine=None), models, models.s)
    legacy = {k: identity[k] for k in ("model", "probe", "preparation", "size")}
    points = [
        dict(id=i, payload={"spelling": f"Поле {i}"}, vector=v)
        for i, v in enumerate(vectors(1 if drift else 0))
    ]
    index.alias_target = AsyncMock(return_value="terms")
    index.call = AsyncMock(side_effect=[info(legacy), dict(points=points), {"count": 4}])
    index.lookup = AsyncMock(return_value=[[dict(p, score=1)] for p in points[:3]])
    request.return_value = response(vectors())
    if drift:
        with pytest.raises(SearchUnavailable, match="Численное"):
            await index.verify("terms", identity)
        index.lookup.assert_not_awaited()
    else:
        stats = await index.verify("terms", identity)
        assert stats["checked"] == 4 and stats["queries"] == 3
        assert request.await_args.kwargs["payload"]["input"] == [f"поле {i}" for i in range(4)]
    assert index.call.await_args_list[1].args[2]["with_payload"] == ["spelling"]


@pytest.mark.parametrize(
    ("before", "after", "timed_out", "ok"),
    [
        ("old", "new", False, True),
        ("old", "new", True, True),
        ("old", "old", False, False),
        ("old", "old", True, False),
        ("other", "new", False, False),
    ],
)
async def test_switch_rechecks_target_without_replaying_post(
    settings, before, after, timed_out, ok
):
    index = search.ProductVectors(settings)
    index.alias_target = AsyncMock(side_effect=[before, after])
    index.call = AsyncMock(side_effect=[{"exists": True}, TimeoutError() if timed_out else True])
    if ok:
        await index.switch(index.alias, "new", expected="old")
    else:
        with pytest.raises(SearchUnavailable):
            await index.switch(index.alias, "new", expected="old")
    assert [c.args[0] for c in index.call.await_args_list] == (
        ["GET", "POST"] if before == "old" else ["GET"]
    )


async def test_detached_checks_expected_alias_and_never_uses_or_grants_cached_access(client):
    models, _ = client
    identity = await models.identity()
    legacy = {k: identity[k] for k in ("model", "probe", "preparation", "size")}
    index = search.ProductVectors(models.s)
    name = index.alias + "_old"
    index.call = AsyncMock(
        side_effect=lambda _, path: {"aliases": []} if path.endswith("/aliases") else info(legacy)
    )
    index._verify_legacy = AsyncMock(return_value=dict(checked=256))
    index.alias_target = AsyncMock(return_value="current")
    for _ in range(2):
        stats = await index.verify_detached(name, identity, expected_active="current")
        assert stats == {"checked": 256}
    assert index._verify_legacy.await_count == 2 and index._checked is None
    with pytest.raises(SearchUnavailable):
        await index.verify(name, identity)
    for target in ("foreign", "current", index.alias + "_sample_1"):
        with pytest.raises(SearchUnavailable):
            await index.verify_detached(target, identity, expected_active="current")
    index.alias_target.side_effect = ["current", "changed"]
    with pytest.raises(SearchUnavailable, match="изменился"):
        await index.verify_detached(name, identity, expected_active="current")
    assert all(c.args[0] == "GET" for c in index.call.await_args_list)


_HIT = dict(id="b3e06197-6041-4e1f-b872-3da3c2097806", score=0.95)


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        [None],
        [{}],
        [{"points": {}}],
        [{"points": [{"id": _HIT["id"]}]}],
        [{"points": [_HIT | {"id": "bad-id"}]}],
        [{"points": [_HIT | {"score": True}]}],
        [{"points": [_HIT | {"score": float("inf")}]}],
        [{"points": [_HIT | {"score": float("nan")}]}],
        [{"points": [_HIT, _HIT]}],
    ],
)
async def test_bad_search_page_signals_outage_instead_of_empty_or_partial_results(settings, bad):
    index = search.ProductVectors(settings)
    index.call = AsyncMock(return_value=bad)
    with pytest.raises(SearchUnavailable, match="Qdrant"):
        await index.search(index.alias, [[1.0]], 2)


async def test_empty_and_valid_search_pages_remain_distinct(settings):
    index = search.ProductVectors(settings)
    index.call = AsyncMock(return_value=[{"points": []}, {"points": [_HIT]}])
    assert await index.search(index.alias, [[1.0], [2.0]], 2) == [
        [],
        [(_HIT["id"], _HIT["score"])],
    ]
