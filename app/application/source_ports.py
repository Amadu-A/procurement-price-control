# app/application/source_ports.py
"""Данные, которые возвращают адаптеры источников."""

from dataclasses import dataclass
from datetime import date
from typing import Any


class SourceFormatError(ValueError):
    """Файл или публикацию нельзя интерпретировать однозначно."""


class SourceAccessError(ValueError):
    """Получение данных источника не завершилось."""


@dataclass(frozen=True, slots=True)
class SourceDownload:
    url: str
    etag: str | None = None
    last_modified: str | None = None
    not_modified: bool = False


@dataclass(frozen=True, slots=True)
class SourcePriceList:
    price_date: date | None
    rows: list[dict[str, Any]]
    groups: list[dict[str, Any]]
    counts: dict[str, Any]
    issues: list[dict[str, Any]]
    parser_version: str
