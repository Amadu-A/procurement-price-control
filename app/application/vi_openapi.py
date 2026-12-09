# app/application/vi_openapi.py
"""Контракт подключения официального каталога и выборочных оптовых цен."""

import re
from decimal import Decimal, InvalidOperation
from uuid import UUID

from app.application.source_ports import SourceFormatError

BASE = "https://api.vseinstrumenti.ru/open-api"
MOSCOW = "0c5b2444-70a0-4932-980c-b4dc0d3f02b5"
ADAPTER = "vi_openapi"
INN = "7722753969"
KPP = "772301001"
MAX_QUOTES = 20


def amount(value, *, positive: bool = False) -> Decimal | None:
    """Проверяет точность денежных полей PostgreSQL без округления исходных данных."""
    if value is None or value == "":
        return None
    try:
        number = Decimal(str(value).strip())
        if (
            not number.is_finite()
            or number < 0
            or number >= 10**16
            or number.as_tuple().exponent < -8
            or (positive and not number)
        ):
            raise InvalidOperation
        return number
    except (InvalidOperation, ValueError):
        raise SourceFormatError("Некорректная цена или количество OpenAPI", 200) from None


def catalog_price(raw: dict) -> dict:
    """Цена и валюта московского каталога, независимо от ответа products."""
    value = amount(raw.get("price"), positive=True)
    currency = str(raw.get("currencyId") or "").strip().upper()
    return {
        "listed_price": str(value) if value is not None else None,
        "currency": "RUB"
        if currency in {"RUR", "RUB"}
        else currency
        if re.fullmatch("[A-Z]{3}", currency)
        else None,
        "price_flags": {"listed_price": "numeric" if value is not None else "missing"},
    }


def quote_values(product: dict, sku: str) -> dict:
    """Проверяет торговые данные конкретного товара, оставляя сроки в исходном ответе."""
    prices = product.get("prices")
    stock = product.get("stock") or {}
    if (
        str(product.get("sku")) != sku
        or not isinstance(prices, dict)
        or not isinstance(stock, dict)
    ):
        raise SourceFormatError("Ответ products не подтверждает SKU или коммерческие данные", 200)
    wholesale = amount(prices.get("price"), positive=True)
    retail = amount(prices.get("basePrice"), positive=True)
    if wholesale is None and retail is None:
        raise SourceFormatError("В ответе products отсутствуют цены", 200)
    unit = product.get("unit") or None
    if unit is not None and not isinstance(unit, str):
        raise SourceFormatError("Некорректная единица товара products", 200)
    return {
        "wholesale_price": wholesale,
        "retail_price": retail,
        "available_quantity": amount(stock.get("atWarehouse")),
        "price_unit": unit,
        "price_quantity": Decimal(1) if unit else None,
    }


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
