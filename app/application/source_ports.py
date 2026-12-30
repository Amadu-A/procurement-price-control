# app/application/source_ports.py
"""Данные, которые возвращают адаптеры источников."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any


class SourceFormatError(ValueError):
    """Файл или публикацию нельзя интерпретировать однозначно."""

    def __init__(self, message: str, http_status: int | None = None) -> None:
        super().__init__(message)
        self.http_status = http_status


class LdrfReview(SourceFormatError):
    """Формат корректен, но изменение покрытия ЛД требует решения оператора."""


class SourceAccessError(ValueError):
    """Получение данных источника не завершилось."""

    def __init__(
        self,
        message: str,
        http_status: int | None = None,
        *,
        temporary: bool | None = None,
        retry_after: float = 0,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.temporary = (
            http_status in (408, 429, 500, 502, 503, 504) if temporary is None else temporary
        )
        self.retry_after = retry_after


class BrowserUnavailable(SourceAccessError):
    """Браузер недоступен для чтения динамической публикации."""


@dataclass(frozen=True, slots=True)
class SourceCredentials:
    username: str = field(repr=False)
    password: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class SourceConnectionResult:
    ok: bool
    http_status: int | None = None
    error: str | None = None
    checked_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    filename: str | None = None
    published_on: date | None = None
    kipa: dict | None = None


@dataclass(frozen=True, slots=True)
class SourceDownload:
    url: str
    etag: str | None = None
    last_modified: str | None = None
    not_modified: bool = False
    filename: str | None = None
    published_on: date | None = None


@dataclass(frozen=True, slots=True)
class SourcePriceList:
    price_date: date | None
    rows: Iterable[dict[str, Any]]
    groups: list[dict[str, Any]]
    counts: dict[str, Any]
    issues: list[dict[str, Any]]
    parser_version: str
