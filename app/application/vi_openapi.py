# app/application/vi_openapi.py
"""Контракт подключения официального каталога и выборочных оптовых цен."""

import re
from uuid import UUID

BASE = "https://api.vseinstrumenti.ru/open-api"
MOSCOW = "0c5b2444-70a0-4932-980c-b4dc0d3f02b5"
ADAPTER = "vi_openapi"
INN = "7722753969"
KPP = "772301001"
MAX_QUOTES = 20


def profile(url: str, config: dict) -> dict:
    """Оставляет только параметры документированных методов чтения."""
    if url not in (BASE, BASE + "/dev"):
        raise ValueError("Укажите официальный HTTPS-адрес OpenAPI ВсеИнструменты.ру")
    try:
        region = str(UUID(str(config.get("region_id", MOSCOW))))
    except ValueError:
        raise ValueError("Для региона OpenAPI нужен идентификатор ФИАС") from None
    skus = config.get("quote_skus", [])
    if (
        not isinstance(skus, list)
        or len(skus) > MAX_QUOTES
        or any(not isinstance(s, str) or not re.fullmatch(r"[0-9]{1,18}", s) for s in skus)
    ):
        raise ValueError(f"Укажите не более {MAX_QUOTES} отдельных числовых SKU")
    return {"region_id": region, "quote_skus": sorted(set(skus))}
