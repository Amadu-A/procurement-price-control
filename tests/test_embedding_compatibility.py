# tests/test_embedding_compatibility.py
"""Дополнительная проверка Embedding разрешена только для активного товарного индекса."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app.application.specification_name_matching import SearchUnavailable
from app.domain.catalog import fingerprint
from app.infrastructure import embedding_compatibility
from app.infrastructure import specification_search as search
from app.infrastructure.term_index import FORMAT, TermIndex


@pytest.fixture
def case(settings, monkeypatch):
    models = search.SharedModels(settings)
    index = search.ProductVectors(settings)
    target = index.alias + "_20261229"
    saved = dict(model=settings.spec_embedding_model, size=128, preparation=1, probe=[0.125] * 64)
    actual = dict(saved, probe=[0.1255, *saved["probe"][1:]])
    vectors = dict(size=saved["size"], distance="Cosine")
    response = dict(config=dict(metadata=saved, params=dict(vectors=vectors)))
    index.call = AsyncMock(return_value=response)
    index.alias_target = AsyncMock(return_value=target)
    verify = AsyncMock(return_value=dict(checked=12, minimum=0.99999))
    monkeypatch.setattr(search, "verify_catalog", verify)
    return SimpleNamespace(
        settings=settings,
        models=models,
        index=index,
        name=target,
        saved=saved,
        actual=actual,
        vectors=vectors,
        verify=verify,
    )


@pytest.mark.parametrize("delta", [0.0, 0.00009])
async def test_strict_probe_match_needs_no_catalog_or_alias_lookups(case, delta):
    case.actual["probe"][0] = case.saved["probe"][0] + delta
    await case.index.verify(case.name, case.actual)
    case.index.call.assert_awaited_once_with("GET", "/collections/" + case.name)
    case.verify.assert_not_awaited()
    case.index.alias_target.assert_not_awaited()


async def test_parallel_verification_shares_one_positive_result(case):
    async def confirm(*args):
        # Уступаем управление, чтобы одновременно пришли поиск и индексация.
        await asyncio.sleep(0)
        return case.verify.return_value

    case.verify.side_effect = confirm
    await asyncio.gather(*(case.index.verify(case.name, case.actual) for _ in range(4)))
    await case.index.verify(case.name, case.actual)
    case.verify.assert_awaited_once()
    owner, client, collection, dimension = case.verify.await_args.args
    assert owner is case.index and isinstance(client, search.SharedModels)
    assert client.s is case.settings
    assert collection == case.name and dimension == case.actual["size"]
    case.index.alias_target.assert_any_await(case.settings.spec_index_alias)


@pytest.mark.parametrize(
    "change",
    [
        "model",
        "dimension",
        "preparation",
        "other_format",
        "metric",
        "different_direction",
        "nonfinite_saved",
        "nonfinite_actual",
        "empty",
        "short",
        "size_mismatch",
    ],
)
async def test_catalog_verification_cannot_override_contract_mismatch(case, change):
    if change == "model":
        case.actual["model"] = "other-embedding"
    elif change == "dimension":
        case.vectors["size"] += 1
    elif change == "preparation":
        case.saved["preparation"] += 1
    elif change == "other_format":
        case.saved["preparation"] = case.actual["preparation"] = FORMAT
    elif change == "metric":
        case.vectors["distance"] = "Dot"
    elif change == "different_direction":
        case.actual["probe"][0] = 0.17
    elif change == "nonfinite_saved":
        case.saved["probe"][0] = float("nan")
    elif change == "nonfinite_actual":
        case.actual["probe"][0] = float("nan")
    elif change == "empty":
        case.saved["probe"] = case.actual["probe"] = []
    elif change == "short":
        case.saved["probe"].pop()
        case.actual["probe"].pop()
    elif change == "size_mismatch":
        case.actual["probe"].pop()
    with pytest.raises(SearchUnavailable):
        await case.index.verify(case.name, case.actual)
    case.verify.assert_not_awaited()


@pytest.mark.parametrize("alias", ["absent", "sample", "foreign", "terms"])
async def test_wrong_alias_never_enables_catalog_fallback(case, alias):
    index, name = case.index, case.name
    if alias == "absent":
        index.alias_target.return_value = None
    elif alias == "sample":
        name = index.alias + "_sample_20261229"
        index.alias_target.side_effect = lambda a: name if a.endswith("_sample") else None
    elif alias == "foreign":
        index.alias = "other_collection"
    elif alias == "terms":
        index = TermIndex(SimpleNamespace(engine=None), case.models, case.settings)
        index.call = case.index.call
        index.alias_target = AsyncMock(return_value=name)
    with pytest.raises(SearchUnavailable):
        await index.verify(name, case.actual)
    case.verify.assert_not_awaited()


async def test_cache_is_bound_to_both_probes_and_current_collection(case):
    await case.index.verify(case.name, case.actual)
    case.actual["probe"][0] += 0.0002
    await case.index.verify(case.name, case.actual)
    case.saved["probe"][2] -= 0.0002
    await case.index.verify(case.name, case.actual)
    assert case.verify.await_count == 3
    renamed = case.name + "_new"
    case.index.alias_target.return_value = renamed
    with pytest.raises(SearchUnavailable):
        await case.index.verify(case.name, case.actual)
    await case.index.verify(renamed, case.actual)
    assert case.verify.await_count == 4
    assert case.verify.await_args.args[2] == renamed


async def test_cache_is_private_to_one_index_and_dimension(case):
    await case.index.verify(case.name, case.actual)
    other = search.ProductVectors(case.settings)
    other.call = case.index.call
    other.alias_target = case.index.alias_target
    await other.verify(case.name, case.actual)
    assert case.verify.await_count == 2
    case.vectors["size"] = case.saved["size"] = case.actual["size"] = 256
    await other.verify(case.name, case.actual)
    assert case.verify.await_count == 3
    assert case.verify.await_args.args[-1] == 256


async def test_failed_validation_never_grants_cached_access(case):
    case.verify.side_effect = [
        SearchUnavailable("Не прошла контрольная выборка"),
        case.verify.return_value,
    ]
    with pytest.raises(SearchUnavailable):
        await case.index.verify(case.name, case.actual)
    await case.index.verify(case.name, case.actual)
    await case.index.verify(case.name, case.actual)
    assert case.verify.await_count == 2


async def test_alias_changed_while_verifying_invalidates_result(case):
    async def switched(*args):
        case.index.alias_target.return_value = case.name + "_new"
        return case.verify.return_value

    case.verify.side_effect = switched
    with pytest.raises(SearchUnavailable):
        await case.index.verify(case.name, case.actual)
    case.index.alias_target.return_value = case.name
    case.verify.side_effect = None
    await case.index.verify(case.name, case.actual)
    assert case.verify.await_count == 2


async def test_success_cache_expires_in_one_hour(case, monkeypatch):
    now = 100.0
    monkeypatch.setattr(search, "monotonic", lambda: now)
    await case.index.verify(case.name, case.actual)
    now += 3599
    await case.index.verify(case.name, case.actual)
    case.verify.assert_awaited_once()
    now += 1
    await case.index.verify(case.name, case.actual)
    assert case.verify.await_count == 2


class CatalogSample:
    """Синтетические точки отличаются за пределами 64 контрольных координат."""

    dimension = 320
    name = "catalog_fixture"

    def __init__(self, fault=None):
        self.fault = fault
        self.starts = set()
        self.ids = {}
        self.texts = {}
        self.queried = 0
        self.s = SimpleNamespace(spec_embedding_batch=16)

    def vector(self, number, *, current=False):
        vector = [0.0] * self.dimension
        vector[0] = 0.6
        vector[64 + number] = 0.8
        if self.fault == "nonfinite" and not current:
            vector[-1] = float("nan")
        if self.fault == "zero" and current:
            return [0.0] * self.dimension
        if self.fault == "other_tail" and current:
            vector[64 + number] = -0.8
        return vector

    async def call(self, method, path, body):
        assert method == "POST" and path == f"/collections/{self.name}/points/scroll"
        assert body["limit"] == 16 and body["with_vector"] and body["with_payload"]
        start = UUID(body["offset"])
        self.starts.add(start)
        if self.fault == "missing" and len(self.ids) >= 240:
            return {"points": []}
        points = []
        for i in range(16):
            number = len(self.ids)
            ident = str(UUID(int=start.int + i))
            label = f"Позиция каталога {number}"
            self.ids[number] = ident
            self.texts[label] = number
            payload = dict(product_id=ident, name=label)
            payload["fingerprint"] = fingerprint(payload)
            points.append(dict(id=ident, payload=payload, vector=self.vector(number)))
        return {"points": points}

    async def embed(self, texts):
        assert 0 < len(texts) <= self.s.spec_embedding_batch
        return [self.vector(self.texts[text], current=True) for text in texts]

    async def search(self, name, vectors, top_k):
        assert name == self.name and top_k == 50 and len(vectors) % 2 == 0
        self.queried += len(vectors)
        results = []
        for i, vector in enumerate(vectors):
            number = max(range(64, self.dimension), key=lambda k: abs(vector[k])) - 64
            changed = self.fault == "search" and i >= len(vectors) // 2
            prefix = 2**64 + (1000 if changed else 1)
            first = str(UUID(int=prefix - 1)) if changed else self.ids[number]
            hits = [(first, 1.0)]
            hits.extend((str(UUID(int=prefix + j)), 0.9 - j / 100) for j in range(top_k - 1))
            results.append(hits)
        return results


async def test_complete_catalog_check_reads_different_windows_and_compares_both_rankings():
    sample = CatalogSample()
    result = await embedding_compatibility.verify_catalog(
        sample, sample, sample.name, sample.dimension
    )
    assert result["checked"] == 256
    assert len(sample.starts) == 16 and len(set(sample.ids.values())) == 256
    assert sample.queried == 512


@pytest.mark.parametrize("fault", ["nonfinite", "zero", "other_tail", "search", "missing"])
async def test_invalid_or_incomplete_catalog_samples_are_rejected(fault):
    sample = CatalogSample(fault)
    with pytest.raises(SearchUnavailable):
        await embedding_compatibility.verify_catalog(sample, sample, sample.name, sample.dimension)


class ApproximateSample(CatalogSample):
    """Два маршрута приближённого поиска, одна и та же первая точка."""

    async def call(self, method, path, body):
        if path.endswith("/scroll"):
            return await super().call(method, path, body)
        assert path == f"/collections/{self.name}/points" and method == "POST"
        assert body["with_vector"] and not body["with_payload"]
        if self.fault == "incomplete":
            return []
        result = []
        for key in body["ids"]:
            v = self.vector(0)
            if key != self.ids[0]:
                v[64] = 0.0
                v[65] = -0.8 if UUID(key).int < 2**64 + 500 else 0.8
            result.append(dict(id=key, vector=v))
        return result

    async def embed(self, texts):
        result = await super().embed(texts)
        if self.fault == "different" and self.texts[texts[0]] == 0:
            result[0][65] = 0.01
        return result

    async def search(self, name, vectors, top_k):
        rows = await super().search(name, vectors, top_k)
        if self.queried == len(rows):
            for i in range(3 if self.fault == "multiple" else 1):
                row = rows[len(rows) // 2 + i]
                row[1:] = [(str(UUID(int=2**64 + 600 + j)), 0.7) for j in range(49)]
        return rows


async def test_single_approximation_outlier_needs_same_exact_neighbors():
    sample = ApproximateSample()
    result = await embedding_compatibility.verify_catalog(
        sample, sample, sample.name, sample.dimension
    )
    assert result["reranked"] == 1
    assert result["worst50"] == 1 / 50 and result["top50"] < 1


@pytest.mark.parametrize("fault", ["multiple", "incomplete", "different"])
async def test_approximation_cannot_conceal_changed_neighbors(fault):
    sample = ApproximateSample(fault)
    with pytest.raises(SearchUnavailable):
        await embedding_compatibility.verify_catalog(sample, sample, sample.name, sample.dimension)
