# app/application/kimi_port.py
"""Результат отказа провайдера без текста внешней ошибки и заголовков."""

import re
import unicodedata


def query(payload: dict, *, lite: bool = False, legacy: bool = False) -> str:
    """Полное исходное наименование без заметок и реквизитов учёта."""

    def clean(value):
        return " ".join(unicodedata.normalize("NFC", value or "").split())

    name = clean(payload["name"])
    for field in ("article", "brand"):
        value = clean(payload.get(field))
        if value and not re.search(r"(?<!\w)" + re.escape(value) + r"(?!\w)", name, re.I):
            name += " " + value
    region = clean(payload.get("region"))
    unit = clean(payload.get("unit"))
    target = f"Купить {name} {region}".rstrip()
    if legacy:
        return target + (f" · Единица измерения — {unit}" if lite and unit else "")
    quantity = clean(payload.get("quantity"))
    if lite:
        amount = (
            f"Нужно {quantity} {unit}".rstrip()
            if quantity
            else (f"Единица измерения — {unit}" if unit else "")
        )
        return f"Товар — {name}. Регион — {region}." + (
            " " + amount.rstrip(".") + "." if amount else ""
        )
    return " ".join(filter(None, (target, quantity, unit)))


class KimiError(Exception):
    def __init__(
        self, code: str, message: str, *, retry_after: int = 0, metrics: dict | None = None
    ):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after
        self.metrics = metrics or {}
