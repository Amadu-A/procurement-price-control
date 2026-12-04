# tests/test_mapper.py
"""Проверка подтверждённого JSON-контракта Mapper и принадлежности результатов."""

from decimal import Decimal
from uuid import uuid4

import httpx
import pytest

from app.application.mapper_matching import MapperMatching, mapper_document
from app.infrastructure.mapper import Mapper, MapperUnavailable


@pytest.mark.asyncio
async def test_mapper_json_contract_and_replay(monkeypatch, settings):
    settings.mapper_base_url = "https://mapper.example"
    job_id, session_id = uuid4(), uuid4()
    seen = []
    persisted = {}

    class Records:
        async def mapper_lines(self, ident):
            assert ident == session_id
            return [
                {
                    "original_name": "Насос",
                    "unit_code": "шт.",
                    "required_quantity": Decimal(10),
                    "already_ordered_quantity": Decimal(2),
                    "manufacturer": "Производитель",
                    "article": None,
                    "candidate_article": "01-04",
                    "external_line_id": "row-1",
                }
            ]

        async def saved_mapper_job(self, ident, key):
            return persisted.get((ident, key))

        async def register_mapper_job(self, ident, key, remote):
            persisted[(ident, key)] = remote

        async def ensure_mapper_job(self, ident, remote):
            assert (ident, remote) == (session_id, job_id)

    def mock(request):
        seen.append(request)
        if request.method == "POST":
            assert request.url.path == "/api/v1/mappings/import-json"
            assert len(request.headers["Idempotency-Key"]) == 64
            return httpx.Response(202, json={"job_id": str(job_id), "status": "queued"})
        if request.url.path.endswith("/result"):
            return httpx.Response(
                200, json={"items": [{"index": 0, "confirmed": False, "selection": None}]}
            )
        return httpx.Response(200, json={"status": "ready_for_review"})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **options: client(transport=httpx.MockTransport(mock), **options),
    )
    service = MapperMatching(Records(), Mapper(settings))
    assert await service.submit(session_id) == job_id
    assert await service.submit(session_id) == job_id
    assert len(seen) == 1
    actual = seen[0].content
    assert b'"Quantity":"8"' in actual
    assert b'"Article":"01-04"' in actual
    assert (await service.status(session_id, job_id))["status"] == "ready_for_review"
    page = await service.results(session_id, job_id, 0, 25)
    assert page["items"] == [
        {"index": 0, "confirmed": False, "selection": None, "external_line_id": "row-1"}
    ]


@pytest.mark.asyncio
async def test_mapper_disabled_is_explicit(settings):
    client = Mapper(settings)
    assert (await client.search("насос"))["status"] == "disabled"
    with pytest.raises(MapperUnavailable, match="не настроен"):
        await client.submit(mapper_document(uuid4(), []), "idempotency-key")
