# app/domain/santech_response.py
"""Пакетный контракт для собственных цитат. Измерения восстанавливаются по подписям."""

import json
import re

from app.domain.catalog_enrichment import model_row

PROMPT = """Верни JSON с ключами row_id. Для каждого товара строго четыре столбца через | в одной строке:
тип|модель|материал|цвет. Для отсутствующего столбца ставь прочерк -. Не объединяй столбцы.
Копируй буквальную цитату из name или note данного товара. Тип — первое существительное.
Модель — полное техническое обозначение с индексами, ведущими нулями и суффиксами. Не выдавай за модель бренд, артикул в конце, типоразмер, стандарт, марку стали, PN, DN и модель совместимой детали.
Материал только самого изделия. Цвет — название цвета. Бренд и артикул дают только контекст. Не повторяй supplied.
Например {"0":"Кран|AB-501.00|латунь|-","1":"Труба|-|ПП|белая","2":"Насос|MK 500|-|-","3":"Кольцо|-|-|-"}."""
LABELS = ("Тип изделия", "Модель", "Материал", "Цвет")


def schema(rows: list[dict]) -> dict:
    ids = [str(r["row_id"]) for r in rows]
    return {
        "type": "object",
        "properties": {
            k: {"type": "string", "pattern": r"^[^|]+[|][^|]+[|][^|]+[|][^|]+$"} for k in ids
        },
        "required": ids,
        "additionalProperties": False,
    }


def supplier_row(index: int, fields: dict) -> dict:
    return dict(model_row(index, fields), catalog_name=fields["name"], santech=True)


def context(row: dict) -> dict:
    return {
        k: v
        for k, v in row.items()
        if k not in ("catalog_name", "santech", "category") and (k == "row_id" or v)
    }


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
