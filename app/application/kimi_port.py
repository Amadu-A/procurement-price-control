# app/application/kimi_port.py
"""Результат отказа провайдера без текста внешней ошибки и заголовков."""

import re
import unicodedata


def query(payload: dict) -> str:
    """Одинаковая публичная строка для двух методов, без количества и данных учёта."""

    def clean(value):
        return " ".join(unicodedata.normalize("NFC", value or "").split())

    name = clean(payload["name"])
    for field in ("article", "brand"):
        value = clean(payload.get(field))
        if value and not re.search(r"(?<!\w)" + re.escape(value) + r"(?!\w)", name, re.I):
            name += " " + value
    return f"Купить {name} {clean(payload.get('region'))}".rstrip()


class KimiError(Exception):
    def __init__(
        self, code: str, message: str, *, retry_after: int = 0, metrics: dict | None = None
    ):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after
        self.metrics = metrics or {}
