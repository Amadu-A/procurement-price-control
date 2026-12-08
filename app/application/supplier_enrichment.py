# app/application/supplier_enrichment.py
"""Проверка синтаксиса адреса поставщика без обращения к сети."""

from urllib.parse import urlsplit


def supplier_url(value: str | None) -> str | None:
    if not value or any(ord(char) < 33 or char == "\\" for char in value):
        return None
    try:
        parts = urlsplit(value)
        if (
            parts.scheme in {"http", "https"}
            and parts.hostname
            and parts.username is None
            and parts.password is None
            and parts.port in {None, 80 if parts.scheme == "http" else 443}
            and not parts.fragment
        ):
            return value
    except ValueError:
        return None
    return None


def supplier_origin(value: str) -> tuple[str, str, int]:
    parts = urlsplit(value)
    return (
        parts.scheme,
        parts.hostname or "",
        parts.port or (443 if parts.scheme == "https" else 80),
    )


def product_url(value: str | None) -> str | None:
    """Проверяет адрес пользовательской ссылки товара без запросов сети."""
    if not value or any(ord(c) < 33 or ord(c) == 127 or c == "\\" for c in value):
        return None
    try:
        parts = urlsplit(value)
        if (
            parts.scheme in {"http", "https"}
            and parts.hostname
            and parts.username is None
            and parts.password is None
            and (parts.port is None or parts.port > 0)
        ):
            return value
    except ValueError:
        pass
    return None
