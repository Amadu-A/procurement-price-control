# app/infrastructure/sources/drive_facts.py
"""Зависимые режимы электропривода в порядке исходных колонок. Одиночное значение не размножается."""

import re
from decimal import Decimal

from app.domain.characteristics import decimal_text
from app.infrastructure.sources.matrix_book import flat


def normalize(value):
    text = flat(value).replace(",", ".")
    return decimal_text(Decimal(text)) if re.fullmatch(r"\d+(?:\.\d+)?", text) else text


def modes(facts: dict, fields: dict) -> list[dict]:
    result = []
    for name, (value, unit) in fields.items():
        if not flat(value) or flat(value) in ("-", "—"):
            continue
        parts = [normalize(x) for x in flat(value).split("/")]
        if len(parts) == 1 or not all(re.fullmatch(r"\d+(?:\.\d+)?", x) for x in parts):
            facts[name] = (normalize(value), unit)
            continue
        while len(result) < len(parts):
            result.append({})
        facts[name + " по режимам"] = (" / ".join(parts), unit)
        for i, part in enumerate(parts):
            result[i][name] = dict(value=part, unit=unit)
    return result


def dimensions(text):
    return re.sub(r"\s*[xхXХ*×]\s*", "×", flat(text))
