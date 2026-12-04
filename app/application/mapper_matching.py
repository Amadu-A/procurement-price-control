# app/application/mapper_matching.py
"""Запрос к Mapper по конкретной потребности с привязкой внешнего задания."""

from typing import Protocol
from uuid import UUID

from app.domain.catalog import fingerprint


class MapperJobs(Protocol):
    async def mapper_lines(self, session_id: UUID) -> list[dict]: ...
    async def saved_mapper_job(self, session_id: UUID, key: str) -> UUID | None: ...
    async def register_mapper_job(self, session_id: UUID, key: str, mapper_id: UUID) -> None: ...
    async def ensure_mapper_job(self, session_id: UUID, mapper_id: UUID) -> None: ...


class MapperPort(Protocol):
    async def submit(self, document: dict, key: str) -> UUID: ...
    async def status(self, mapper_id: UUID) -> dict: ...
    async def results(self, mapper_id: UUID, offset: int, limit: int) -> dict: ...


class MapperMatching:
    def __init__(self, jobs: MapperJobs, mapper: MapperPort) -> None:
        self.jobs = jobs
        self.mapper = mapper

    async def submit(self, session_id: UUID) -> UUID:
        lines = await self.jobs.mapper_lines(session_id)
        document = mapper_document(session_id, lines)
        key = fingerprint(document)
        job_id = await self.jobs.saved_mapper_job(session_id, key)
        if job_id is None:
            job_id = await self.mapper.submit(document, key)
            await self.jobs.register_mapper_job(session_id, key, job_id)
        return job_id

    async def status(self, session_id: UUID, mapper_id: UUID) -> dict:
        await self.jobs.ensure_mapper_job(session_id, mapper_id)
        return await self.mapper.status(mapper_id)

    async def results(self, session_id: UUID, mapper_id: UUID, offset: int, limit: int) -> dict:
        await self.jobs.ensure_mapper_job(session_id, mapper_id)
        info = await self.mapper.results(mapper_id, offset, limit)
        lines = await self.jobs.mapper_lines(session_id)
        for row in info.get("items", []):
            index = row.get("index")
            if isinstance(index, int) and 0 <= index < len(lines):
                row["external_line_id"] = lines[index]["external_line_id"]
        return info


def mapper_document(session_id: UUID, lines: list[dict]) -> dict:
    return {
        "file_name": f"need_{session_id}.json",
        "items": [
            {
                "Caption": row["original_name"],
                "Units": row["unit_code"] or "",
                "Quantity": format(row["required_quantity"] - row["already_ordered_quantity"], "f"),
                "UserComment1": "",
                "Pages": "",
                "Brand": row["manufacturer"] or "",
                "Article": row["article"] or row["candidate_article"] or "",
                "Note": "",
            }
            for row in lines
        ],
    }
