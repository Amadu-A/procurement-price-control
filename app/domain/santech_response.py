# app/domain/santech_response.py
"""Чтение архивных ответов из четырёх столбцов."""

import json
import re

from app.domain.catalog_characteristics_extractor import catalog_row as supplier_row

__all__ = ["supplier_row", "decode"]
LABELS = ("Тип изделия", "Модель", "Материал", "Цвет")


def _entry(idx: str, token: object) -> dict:
    entry = {"row_id": int(idx)}
    if not isinstance(token, str):
        return entry
    values = token.split("|")
    if len(values) == len(LABELS) and all(v.strip() for v in values):
        entry["characteristics"] = [
            {"name": label, "value": literal, "evidence": literal, "unit": None}
            for label, value in zip(LABELS, values, strict=True)
            if (literal := value.strip()) not in {"-", "—", "–"}
        ]
    return entry


def decode(content: str) -> list[dict]:
    """Дочитывает только целые строки без перезаписи одного и того же row_id."""
    if not isinstance(content, str) or not content.lstrip().startswith("{"):
        return []
    decoder = json.JSONDecoder()
    tail = content.lstrip()[1:].lstrip()
    result = []
    while m := re.match(r'"([0-9]{1,6})"\s*:\s*', tail):
        tail = tail[m.end() :]
        try:
            token, end = decoder.raw_decode(tail)
        except ValueError:
            result.append({"row_id": int(m[1])})
            break
        result.append(_entry(m[1], token))
        tail = tail[end:].lstrip()
        if not tail.startswith(","):
            break
        tail = tail[1:].lstrip()
    return result
