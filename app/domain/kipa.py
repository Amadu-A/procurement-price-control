# app/domain/kipa.py
"""Контракт общего источника насосов КИПА."""

from collections.abc import Mapping
from typing import Any

URL = "https://www.kipa.ru/docs/"
HOSTS = ("www.kipa.ru", "kipa.ru")
PARTS = {"CNK": "ЦНК", "MNV": "МНВ", "INK": "ИНК", "INL": "ИНЛ"}


def matches(source: Mapping[str, Any]) -> bool:
    return (
        source.get("code") == "kipa_equipment"
        and (source.get("config") or {}).get("parser") == "kipa_xlsx"
    )
