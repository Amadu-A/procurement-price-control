# app/infrastructure/sources/ridan/cold_base.py
"""Значения документов «Ридан», направление холодильной техники."""

import re
from datetime import date
from decimal import Decimal
from typing import Any

type Record = dict[str, Any]


def clean(value: object) -> str:
    return "" if value is None else " ".join(str(value).split())


def money(value: object) -> str | None:
    """Сохранённые в Excel числа имеют 15 значащих цифр. Не округляем до копеек."""
    token = format(value, ".15g") if isinstance(value, float) else clean(value)
    token = token.replace(" ", "").replace(",", ".")
    if not re.fullmatch(r"\d+(?:\.\d+)?(?:e[+-]?\d{1,3})?", token, re.I):
        return None
    amount = Decimal(token)
    return format(amount, "f") if amount > 0 else None


def fact(name: str, value: object, source: str, unit: str | None = None) -> Record:
    return {"name": name, "value": clean(value), "unit": unit, "source": source}


def document_date(text: str) -> str | None:
    value = re.search(r"(?<!\d)(\d{2})[./_-]?(\d{2})[./_-]?(20\d\d)(?!\d)", text)
    if value:
        day, month, year = map(int, value.groups())
        return date(year, month, day).isoformat()
    return None
