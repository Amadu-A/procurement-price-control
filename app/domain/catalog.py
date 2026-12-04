# app/domain/catalog.py
"""Идентификация товара и стабильные представления исходных значений."""

import hashlib
import json
import unicodedata
from datetime import date
from decimal import Decimal
from typing import Any


def json_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_value(v) for v in value]
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def fingerprint(value: Any) -> str:
    encoded = json.dumps(json_value(value), ensure_ascii=False, sort_keys=True, allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def normalize_text(value: Any) -> str | None:
    if value is None:
        return None
    return " ".join(unicodedata.normalize("NFKC", str(value)).split()) or None


def normalized(value: Any) -> str:
    return (normalize_text(value) or "").casefold()


def identity_key(source: Any, item_key: str, values: dict[str, Any]) -> str:
    manufacturer, mpn = (normalized(values.get(key)) for key in ("manufacturer", "mpn"))
    if manufacturer and mpn:
        evidence = [manufacturer, mpn]
        evidence.extend(
            normalized(values.get(k))
            for k in ("unit", "model", "series", "mark", "technical_characteristics")
        )
        return "mpn:" + fingerprint(evidence)
    return "source:" + fingerprint([str(source), item_key])
