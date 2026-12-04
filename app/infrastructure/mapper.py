# app/infrastructure/mapper.py
"""Клиент подтверждённых маршрутов поиска и подбора Mapper."""

from uuid import UUID

import httpx

from app.application.source_ports import SourceAccessError
from app.settings import Settings


class MapperUnavailable(SourceAccessError):
    """Mapper не сконфигурирован или отклонил выполнение."""


class Mapper:
    def __init__(self, settings: Settings) -> None:
        self.url = settings.mapper_base_url.rstrip("/")
        self.api_key = settings.mapper_api_key.get_secret_value()
        self.timeout = min(settings.http_timeout_seconds, 10)

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        payload: dict | None = None,
        key: str | None = None,
    ) -> dict:
        if not self.url:
            raise MapperUnavailable("Mapper не настроен")
        headers = {"X-API-Key": self.api_key}
        if key:
            headers["Idempotency-Key"] = key
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                result = await client.request(
                    method,
                    self.url + "/api/v1" + path,
                    params=params,
                    json=payload,
                    headers=headers,
                )
                result.raise_for_status()
                body = result.json()
                if not isinstance(body, dict):
                    raise MapperUnavailable("Mapper вернул неожиданный формат результата")
                return body
        except httpx.HTTPStatusError as error:
            raise MapperUnavailable(f"Mapper вернул HTTP {error.response.status_code}") from error
        except (httpx.HTTPError, ValueError) as error:
            raise MapperUnavailable(f"Mapper недоступен ({type(error).__name__})") from error

    async def search(self, query: str, limit: int = 10) -> dict:
        if not self.url:
            return {"status": "disabled", "items": []}
        payload = await self.request("GET", "/catalog/items", params={"q": query, "limit": limit})
        if not isinstance(payload.get("items"), list):
            raise MapperUnavailable("Mapper вернул неожиданный формат каталога")
        return {"status": "available", "items": payload["items"]}

    async def submit(self, document: dict, key: str) -> UUID:
        payload = await self.request("POST", "/mappings/import-json", payload=document, key=key)
        try:
            return UUID(payload["job_id"])
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise MapperUnavailable("Mapper не вернул идентификатор задания") from error

    async def status(self, mapper_id: UUID) -> dict:
        return await self.request("GET", f"/mappings/{mapper_id}")

    async def results(self, mapper_id: UUID, offset: int, limit: int) -> dict:
        return await self.request(
            "GET", f"/mappings/{mapper_id}/result", params={"offset": offset, "limit": limit}
        )
