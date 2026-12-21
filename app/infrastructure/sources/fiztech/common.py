# app/infrastructure/sources/fiztech/common.py
"""Восстановление исходных обозначений и десятичных сумм в ценовых ячейках."""

import re
from decimal import Decimal
from unicodedata import normalize


def clean(text: str | None) -> str:
    return " ".join(normalize("NFC", text or "").split())


def money(text: str | None) -> str | None:
    value = clean(text).lower().replace(" ", "")
    if value in ("", "-", "–", "—", "−", "позапросу", "запрос", "подзапрос"):
        return None
    if not re.fullmatch(r"\d{1,10}(?:[.,]\d{1,2})?", value):
        raise ValueError(f"ФИЗТЕХ · некорректная цена «{clean(text)[:60]}»")
    number = Decimal(value.replace(",", "."))
    if number <= 0:
        raise ValueError("ФИЗТЕХ · цена должна быть положительной")
    return format(number, "f")
