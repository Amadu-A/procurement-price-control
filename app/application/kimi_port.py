# app/application/kimi_port.py
"""Результат отказа провайдера без текста внешней ошибки и заголовков."""

import re
import unicodedata


def query(payload: dict, *, lite: bool = False) -> str:
    """Публичная строка запроса, без количества и данных учёта."""

    def clean(value):
        return " ".join(unicodedata.normalize("NFC", value or "").split())

    name = clean(payload["name"])
    for field in ("article", "brand"):
        value = clean(payload.get(field))
        if value and not re.search(r"(?<!\w)" + re.escape(value) + r"(?!\w)", name, re.I):
            name += " " + value
    target = f"Купить {name} {clean(payload.get('region'))}".rstrip()
    if lite and (u := clean(payload.get("unit"))):
        target += f" · Единица измерения — {u}"
    return target


class KimiError(Exception):
    def __init__(
        self, code: str, message: str, *, retry_after: int = 0, metrics: dict | None = None
    ):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after
        self.metrics = metrics or {}
