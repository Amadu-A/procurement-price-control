# app/application/supplier_connections.py
"""Настройка источника и проверка тем же способом, которым получает прайс воркер."""

import asyncio
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Protocol
from urllib.parse import unquote, urlsplit
from uuid import UUID

from app.application.source_ports import (
    SourceAccessError,
    SourceConnectionResult,
    SourceCredentials,
    SourceDownload,
    SourceFormatError,
)
from app.application.supplier_enrichment import supplier_origin, supplier_url
from app.application.supplier_profiles import source_profile
from app.application.vi_openapi import ADAPTER, profile
from app.domain import cnp, kipa, metallservis, ridan
from app.domain.catalog import fingerprint
from app.domain.ldrf import URL as LDRF_URL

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
_CONNECTION_CONFIG_FIELDS = ("allowed_hosts", "link_text", "auth_form", "page_fields", "region_id")


class ConnectionSettingsError(ValueError):
    """Настройки подключения неполны или противоречат друг другу."""


def managed_ldrf_host(url: str) -> bool:
    """Адрес ЛД зарезервирован для одного серверного экспорта, включая IDN и www."""
    host = (urlsplit(url).hostname or "").rstrip(".").removeprefix("www.")
    return host in {urlsplit(LDRF_URL).hostname, "лд.рф"}


def managed_cnp_page(url: str) -> bool:
    """Страница с двумя сериями требует сверки форматов и дат перед публикацией."""
    page, registered = urlsplit(url), urlsplit(cnp.BASE)
    host = (page.hostname or "").rstrip(".").removeprefix("www.")
    owner = (registered.hostname or "").removeprefix("www.")
    return host == owner and page.path.rstrip("/") == registered.path.rstrip("/")


def managed_ridan_page(url: str) -> bool:
    """Страница серий не должна становиться обычной ссылкой на первый Excel-файл."""
    page, registered = urlsplit(url), urlsplit(ridan.BASE)
    host = (page.hostname or "").rstrip(".").removeprefix("www.")
    return host == registered.hostname and (
        unquote(page.path).strip("/").casefold() == registered.path.strip("/").casefold()
    )


def managed_metallservis_page(url: str) -> bool:
    """Общий московский ZIP и его страница обслуживаются одним источником."""
    page = urlsplit(url)
    host = (page.hostname or "").rstrip(".").removeprefix("www.")
    return host == urlsplit(metallservis.BASE).hostname and unquote(page.path).strip(
        "/"
    ).casefold() in {"price/msk", "prices/metserv.zip"}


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
        *,
        adl_probe: Callable[[dict], Awaitable[SourceConnectionResult]] | None = None,
        ridan_probe: Callable[[], Awaitable[SourceConnectionResult]] | None = None,
        metallservis_probe: Callable[[dict], Awaitable[SourceConnectionResult]] | None = None,
        kipa_discover: Callable[[dict], Awaitable[dict]] | None = None,
    ) -> None:
        self.repository = repository
        self.downloader = downloader
        self.credentials = credentials
        self.directory = directory
        self.adl_probe = adl_probe
        self.ridan_probe = ridan_probe
        self.metallservis_probe = metallservis_probe
        self.kipa_discover = kipa_discover
        self.slots = asyncio.Semaphore(3)
        self._checks: dict[str, asyncio.Task] = {}
        self._recent: dict[str, tuple[float, SourceConnectionResult]] = {}

    async def primary(self, supplier_id: UUID | None, changes: dict) -> SourceChange:
        source = await self.repository.primary_source(supplier_id) if supplier_id else None
        updates = dict(changes)
        if "url" in updates:
            updates["enabled"] = bool(updates["url"])
        return await self.prepare(source, updates, check=True)

    async def prepare(
        self, current: dict | None, changes: dict, *, check: bool = False
    ) -> SourceChange:
        if (
            current
            and current["adapter"] == "fiztech"
            and changes.keys()
            - {
                "enabled",
                "refresh_interval_hours",
                "refresh_time",
                "refresh_weekday",
                "respect_robots_txt",
            }
        ):
            raise ConnectionSettingsError(
                "Для серии ФИЗТЕХ доступно управление подключением и расписанием"
            )
        updated = self.settings(current, changes)
        if current and current["adapter"] in {"ldrf", "cnp", "ridan", "metallservis"}:
            # Даже verify_connection не должен инициировать отдельный экспорт.
            return SourceChange(dict(changes), current["id"], current["revision"])
        reset = not current or not same_connection(current, updated)
        if reset:
            updated.update(connection_columns(None))
        if check and updated["url"] and updated["enabled"] and updated.get("connection_ok") is None:
            updated.update(
                connection_columns(await self.probe({**(current or {}), **updated}, reuse=True))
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
        result = await self.probe({**(current or {}), **proposed, "id": source_id})
        if current and same_connection(current, proposed):
            await self.repository.record_connection(current, result)
        return result

    def settings(self, current: dict | None, changes: dict) -> dict:
        if current and current.get("adapter") in {"ldrf", "cnp", "ridan", "metallservis"}:
            is_cnp = current["adapter"] == "cnp"
            if is_cnp and current.get("code") != cnp.RETAIL:
                raise ConnectionSettingsError("Расписание ЗИП задаётся в общем источнике CNP")
            if changes.keys() - {"refresh_interval_hours", "refresh_time", "refresh_weekday"}:
                name = {
                    "cnp": "CNP",
                    "ldrf": "ТД ЛД",
                    "ridan": "Ридан",
                    "metallservis": "МЕТАЛЛСЕРВИС",
                }[current["adapter"]]
                raise ConnectionSettingsError(f"Для {name} можно изменить только расписание")
            return {**current, **changes}
        if (
            current
            and current.get("adapter") == "adl"
            and changes.keys()
            - {
                "enabled",
                "refresh_interval_hours",
                "refresh_time",
                "refresh_weekday",
            }
        ):
            raise ConnectionSettingsError("Для АДЛ доступно управление подключением и расписанием")
        if (current and current["config"].get("listing")) or (changes.get("config") or {}).get(
            "listing"
        ):
            raise ConnectionSettingsError("Профиль обхода управляется реестром поставщика")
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
            "refresh_time": "03:00",
            "refresh_weekday": 0,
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
        if current and kipa.matches(current):
            if (
                url not in (None, kipa.URL)
                or values["auth_required"]
                or values["kind"] != "xlsx"
                or values["adapter"] != "generic"
                or config.get("parser") != "kipa_xlsx"
            ):
                raise ConnectionSettingsError("КИПА · требуется открытая страница " + kipa.URL)
            if url:
                config["allowed_hosts"] = list(kipa.HOSTS)
        elif url == kipa.URL:
            raise ConnectionSettingsError("Для документации КИПА используйте источник насосов КИПА")
        if values["kind"] == "openapi":
            if (
                values["adapter"] != ADAPTER
                or values["auth_required"]
                or changes.get("auth_username")
                or changes.get("auth_password")
            ):
                raise ConnectionSettingsError("Для официального OpenAPI используется токен сервиса")
            try:
                values["config"] = profile(url, config)
            except ValueError as exc:
                raise ConnectionSettingsError(str(exc)) from None
            if (
                current
                and current.get("last_checked_at")
                and (
                    current["config"].get("region_id") != values["config"]["region_id"]
                    or current["url"] != url
                )
            ):
                raise ConnectionSettingsError(
                    "Для другого региона или контура API создайте отдельную серию OpenAPI"
                )
            if not values["enabled"] and values["refresh_interval_hours"]:
                raise ConnectionSettingsError("Для расписания включите источник OpenAPI")
            values.update(full_catalog=False, auth_credentials_encrypted=None)
            return values
        if url and not supplier_url(url):
            raise ConnectionSettingsError("Укажите корректный адрес прайс-листа")
        if url and managed_ldrf_host(url):
            raise ConnectionSettingsError("Для API ТД ЛД используйте управляемый источник")
        if url and managed_cnp_page(url):
            raise ConnectionSettingsError("Для прайсов CNP используйте управляемый источник")
        if (
            values["adapter"] == "metallservis"
            or config.get("parser") == "metallservis"
            or (url and managed_metallservis_page(url))
        ):
            raise ConnectionSettingsError("Для МЕТАЛЛСЕРВИС используйте управляемый источник")
        if values["adapter"] == "ridan" or (url and managed_ridan_page(url)):
            raise ConnectionSettingsError("Для прайсов Ридан используйте управляемый источник")
        if values["enabled"] and not url:
            raise ConnectionSettingsError("Для интернет-обновления укажите адрес прайс-листа")
        if not url or not values["enabled"]:
            if changes.get("refresh_interval_hours"):
                raise ConnectionSettingsError("Для расписания нужен подключённый адрес прайса")
            values["refresh_interval_hours"] = 0
        if values["adapter"] == "adl":
            # Профиль и политика хостов задаются при регистрации источника.
            return values
        if url:
            host = urlsplit(url).hostname
            hosts = config.get("allowed_hosts", [])
            if host not in hosts:
                config["allowed_hosts"] = [*hosts, host]
        if values["kind"] == "xlsx" and values["adapter"] == "generic":
            config = source_profile(url, config)
        previous_config = (current or {}).get("config", {})
        if "config" in changes:
            for field in ("respect_robots_txt", "robots_exempt_hosts"):
                if field in previous_config:
                    config.setdefault(field, previous_config[field])
        if url:
            config.setdefault("respect_robots_txt", False)
        elif "respect_robots_txt" not in changes:
            config.pop("respect_robots_txt", None)
        if "respect_robots_txt" in changes:
            config["respect_robots_txt"] = changes["respect_robots_txt"]
        if config.get("respect_robots_txt") is False:
            if not url:
                raise ConnectionSettingsError("Для исключения robots.txt укажите адрес публикации")
            old_url = (current or {}).get("url")
            if old_url and urlsplit(old_url).hostname != host:
                config["respect_robots_txt"] = True
            else:
                exempt = config.get("robots_exempt_hosts", config["allowed_hosts"])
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

    async def probe(self, source: dict, *, reuse: bool = False) -> SourceConnectionResult:
        """Совмещает одновременные проверки большого архива одной серии OpenAPI."""
        if kipa.matches(source):
            if self.kipa_discover is None:
                raise ConnectionSettingsError("Проверка документации КИПА не настроена")
            async with self.slots:
                try:
                    manifest = await self.kipa_discover(source)
                except (SourceAccessError, SourceFormatError) as error:
                    return SourceConnectionResult(False, error.http_status, str(error))
                return SourceConnectionResult(True, 200, kipa=manifest)
        if source.get("adapter") == "ldrf" or managed_ldrf_host(source.get("url") or ""):
            raise ConnectionSettingsError("Подключение ТД ЛД проверяется при обновлении прайса")
        if source.get("adapter") == "cnp" or managed_cnp_page(source.get("url") or ""):
            raise ConnectionSettingsError("Подключение CNP проверяется при обновлении прайсов")
        if source.get("adapter") == "metallservis" or managed_metallservis_page(
            source.get("url") or ""
        ):
            if (
                source.get("adapter") != "metallservis"
                or source.get("code") != "metallservis"
                or source.get("url") != metallservis.BASE
                or self.metallservis_probe is None
            ):
                raise ConnectionSettingsError("Проверка страницы МЕТАЛЛСЕРВИС не настроена")
            async with self.slots:
                return await self.metallservis_probe(source)
        if source.get("adapter") == "ridan" or managed_ridan_page(source.get("url") or ""):
            if (
                source.get("adapter") != "ridan"
                or source.get("code") != "ridan"
                or source.get("url") != ridan.BASE
                or self.ridan_probe is None
            ):
                raise ConnectionSettingsError("Проверка реестра Ридан не настроена")
            async with self.slots:
                return await self.ridan_probe()
        if source.get("adapter") == "adl":
            if self.adl_probe is None:
                raise ConnectionSettingsError("Проверка реестра АДЛ не настроена")
            async with self.slots:
                return await self.adl_probe(source)
        if source["kind"] != "openapi":
            return await self._probe(source)
        key = fingerprint([source.get("id"), source["url"], source["config"]])
        now = monotonic()
        self._recent = {k: v for k, v in self._recent.items() if v[0] > now}
        if reuse and key in self._recent:
            return self._recent[key][1]
        if key not in self._checks:

            async def run() -> SourceConnectionResult:
                try:
                    result = await self._probe(source)
                    if len(self._recent) < 128:
                        self._recent[key] = (monotonic() + 30, result)
                    return result
                finally:
                    self._checks.pop(key, None)

            self._checks[key] = asyncio.create_task(run())
        return await asyncio.shield(self._checks[key])

    async def _probe(self, source: dict) -> SourceConnectionResult:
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
