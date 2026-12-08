# app/application/supplier_connections.py
"""Настройка источника и проверка тем же способом, которым получает прайс воркер."""

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol
from urllib.parse import urlsplit
from uuid import UUID

from app.application.source_ports import (
    SourceAccessError,
    SourceConnectionResult,
    SourceCredentials,
    SourceDownload,
    SourceFormatError,
)
from app.application.supplier_enrichment import supplier_origin, supplier_url

PRIMARY_SOURCE_NAME = "Основной прайс"
_CONNECTION_FIELDS = (
    "url",
    "auth_required",
    "auth_credentials_encrypted",
    "kind",
    "adapter",
    "full_catalog",
    "name",
)
_CONNECTION_CONFIG_FIELDS = ("allowed_hosts", "link_text", "auth_form", "page_fields")


class ConnectionSettingsError(ValueError):
    """Настройки подключения неполны или противоречат друг другу."""


class ConnectionRepository(Protocol):
    async def get_source(self, ident: UUID) -> dict: ...
    async def primary_source(self, supplier_id: UUID) -> dict | None: ...
    async def record_connection(self, source: dict, result: SourceConnectionResult) -> bool: ...


class CredentialStore(Protocol):
    def encrypt(self, url: str, credentials: SourceCredentials) -> str: ...
    def decrypt(self, url: str, token: str) -> SourceCredentials: ...


class DownloadClient(Protocol):
    def download(
        self, source: dict, path: Path, previous: SourceDownload | None
    ) -> SourceDownload: ...


@dataclass(frozen=True, slots=True)
class SourceChange:
    values: dict = field(repr=False)
    source_id: UUID | None
    revision: int | None


def connection_columns(result: SourceConnectionResult | None) -> dict:
    return {
        "connection_ok": result.ok if result else None,
        "connection_http_status": result.http_status if result else None,
        "connection_checked_at": result.checked_at if result else None,
        "connection_error": result.error if result else None,
    }


def same_connection(previous: dict, proposed: dict) -> bool:
    return (
        robots_policy(previous["config"]) == robots_policy(proposed["config"])
        and all(previous.get(field) == proposed.get(field) for field in _CONNECTION_FIELDS)
        and all(
            previous["config"].get(field) == proposed["config"].get(field)
            for field in _CONNECTION_CONFIG_FIELDS
        )
    )


def robots_policy(config: dict) -> tuple[bool, tuple[str, ...]]:
    """Ограничивает сохранённое исключение точными хостами данного источника."""
    if config.get("respect_robots_txt") is not False:
        return True, ()
    allowed = set(config.get("allowed_hosts", []))
    return False, tuple(sorted(allowed.intersection(config.get("robots_exempt_hosts") or [])))


class SupplierConnections:
    def __init__(
        self,
        repository: ConnectionRepository,
        downloader: DownloadClient,
        credentials: CredentialStore,
        directory: Path,
    ) -> None:
        self.repository = repository
        self.downloader = downloader
        self.credentials = credentials
        self.directory = directory
        self.slots = asyncio.Semaphore(3)

    async def primary(self, supplier_id: UUID | None, changes: dict) -> SourceChange:
        source = await self.repository.primary_source(supplier_id) if supplier_id else None
        updates = dict(changes)
        if "url" in updates:
            updates["enabled"] = bool(updates["url"])
        return await self.prepare(source, updates, check=True)

    async def prepare(
        self, current: dict | None, changes: dict, *, check: bool = False
    ) -> SourceChange:
        updated = self.settings(current, changes)
        reset = not current or not same_connection(current, updated)
        if reset:
            updated.update(connection_columns(None))
        if check and updated["url"] and updated["enabled"] and updated.get("connection_ok") is None:
            updated.update(
                connection_columns(await self.probe({**updated, "id": (current or {}).get("id")}))
            )
        elif not reset:
            for name in connection_columns(None):
                updated.pop(name)
        return SourceChange(
            updated, current["id"] if current else None, current["revision"] if current else None
        )

    async def check(self, source_id: UUID | None, changes: dict) -> SourceConnectionResult:
        current = await self.repository.get_source(source_id) if source_id else None
        proposed = self.settings(current, changes)
        if not proposed["url"]:
            raise ConnectionSettingsError("Укажите адрес прайс-листа")
        result = await self.probe({**proposed, "id": source_id})
        if current and same_connection(current, proposed):
            await self.repository.record_connection(current, result)
        return result

    def settings(self, current: dict | None, changes: dict) -> dict:
        defaults = {
            "name": PRIMARY_SOURCE_NAME,
            "url": None,
            "enabled": False,
            "full_catalog": False,
            "config": {},
            "kind": "xlsx",
            "adapter": "generic",
            "auth_required": False,
            "refresh_interval_hours": 0,
            **connection_columns(None),
        }
        editable = defaults.keys() | {"auth_credentials_encrypted"}
        values = {**defaults, **{k: v for k, v in (current or {}).items() if k in editable}}
        values.update(
            {
                k: v
                for k, v in changes.items()
                if k in editable and k != "auth_credentials_encrypted"
            }
        )
        config = deepcopy(values["config"])
        url = values["url"]
        if url and not supplier_url(url):
            raise ConnectionSettingsError("Укажите корректный адрес прайс-листа")
        if values["enabled"] and not url:
            raise ConnectionSettingsError("Для интернет-обновления укажите адрес прайс-листа")
        if not url or not values["enabled"]:
            if changes.get("refresh_interval_hours"):
                raise ConnectionSettingsError("Для расписания нужен подключённый адрес прайса")
            values["refresh_interval_hours"] = 0
        if url:
            host = urlsplit(url).hostname
            hosts = config.get("allowed_hosts", [])
            if host not in hosts:
                config["allowed_hosts"] = [*hosts, host]
        if "respect_robots_txt" in changes:
            config["respect_robots_txt"] = changes["respect_robots_txt"]
        if config.get("respect_robots_txt") is False:
            if not url:
                raise ConnectionSettingsError("Для исключения robots.txt укажите адрес публикации")
            old_url = (current or {}).get("url")
            if old_url and urlsplit(old_url).hostname != host:
                config["respect_robots_txt"] = True
            else:
                exempt = config.get("robots_exempt_hosts", [host])
                if not exempt or not set(exempt) <= set(config["allowed_hosts"]):
                    raise ConnectionSettingsError(
                        "Исключение robots.txt требует разрешённых хостов источника"
                    )
                config["robots_exempt_hosts"] = sorted(set(exempt))
        if config.get("respect_robots_txt") is not False:
            config.pop("robots_exempt_hosts", None)
        values["config"] = config
        if values["kind"] == "web":
            if not url or not {"name", "listed_price"} <= config.get("page_fields", {}).keys():
                raise ConnectionSettingsError(
                    "Для карточки товара нужны адрес и XPath полей name и listed_price"
                )
            values["full_catalog"] = False
        values["auth_credentials_encrypted"] = self.credentials_for(values, current, changes)
        return values

    def credentials_for(self, values: dict, current: dict | None, changes: dict) -> str | None:
        if not values["auth_required"]:
            return None
        url = values["url"]
        if not url or urlsplit(url).scheme != "https":
            raise ConnectionSettingsError("Для авторизации поставщика нужен адрес HTTPS")
        username, password = changes.get("auth_username"), changes.get("auth_password")
        original = current or {}
        saved = original.get("auth_credentials_encrypted")
        if (
            saved
            and supplier_origin(original["url"]) == supplier_origin(url)
            and not (username and password)
        ):
            if not username and not password:
                return saved
            previous = self.credentials.decrypt(url, saved)
            username, password = username or previous.username, password or previous.password
        if not username or not password:
            raise ConnectionSettingsError("Введите логин и пароль поставщика")
        return self.credentials.encrypt(url, SourceCredentials(username, password))

    async def probe(self, source: dict) -> SourceConnectionResult:
        async with self.slots:
            return await asyncio.to_thread(self.fetch_for_check, source)

    def fetch_for_check(self, source: dict) -> SourceConnectionResult:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=self.directory) as folder:
                download = self.downloader.download(source, Path(folder) / "price.xlsx", None)
        except (SourceAccessError, SourceFormatError) as error:
            return SourceConnectionResult(False, getattr(error, "http_status", None), str(error))
        if download.not_modified:
            return SourceConnectionResult(False, 304, "Первичная проверка требует HTTP 200")
        return SourceConnectionResult(
            True, 200, filename=download.filename, published_on=download.published_on
        )
