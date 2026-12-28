# app/application/vi_products.py
"""Проверка результатов одного поиска. Условия продажи независимы от принадлежности XML."""

import re
from datetime import datetime
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.application.vi_openapi import MOSCOW, amount
from app.domain.catalog import normalized
from app.domain.rotorica import xml_correction


class RejectedSearch(SourceAccessError):
    """Поставщик отклонил параметры конкретной страницы без отказа в авторизации."""

    def __init__(self, status):
        super().__init__(f"OpenAPI /v1/products вернул HTTP {status}", status)


def delivery(product, now):
    dates = product.get("deliveryDates") or {}
    if not isinstance(dates, dict):
        raise SourceFormatError("Некорректные даты products")
    today = now.astimezone(ZoneInfo("Europe/Moscow")).date()
    valid = []
    for field in ("pickup", "courier"):
        value = dates.get(field)
        if not isinstance(value, str):
            continue
        try:
            day = (
                datetime.fromisoformat(value).date()
                if "-" in value
                else datetime.strptime(value, "%d.%m.%Y").date()
            )
        except ValueError:
            continue
        if day >= today:
            valid.append(day)
    return min(valid).isoformat() if valid else None


def read_product(raw, region, now):
    sku = str(raw.get("sku", ""))
    if not re.fullmatch(r"[0-9]{1,18}", sku) or region != MOSCOW:
        raise SourceFormatError("Неверный SKU или регион products")
    for key in ("name", "brandName", "productCode", "unit", "siteUrl"):
        if raw.get(key) is not None and not isinstance(raw[key], str):
            raise SourceFormatError("Неверный тип поля products")
    name = (raw.get("name") or "").strip()
    if not name or "\x00" in name:
        raise SourceFormatError("Нет названия products")
    url = raw.get("siteUrl", "") or ""
    parts = urlsplit(url)
    if url and (
        parts.scheme != "https"
        or parts.netloc not in ("www.vseinstrumenti.ru", "vseinstrumenti.ru")
    ):
        raise SourceFormatError("Неподтверждённая ссылка products")
    stock = raw.get("stock")
    if stock is None:
        stock = {}
    prices = raw.get("prices")
    if prices is None:
        prices = {}
    if not isinstance(stock, dict) or not isinstance(prices, dict):
        raise SourceFormatError("Неверное представление остатков или цен")
    qty = amount(stock.get("atWarehouse"))
    day = delivery(raw, now)
    supply = "stock" if qty else "order" if day else "zero" if qty == 0 else "unknown"
    wholesale = amount(prices.get("price")) or None
    retail = amount(prices.get("basePrice")) or None
    unit = (raw.get("unit") or "").strip()
    currency = prices.get("currency") or raw.get("currency") or "RUB"
    if currency not in ("RUB", "RUR"):
        raise SourceFormatError("Неподтверждённая валюта products")
    specs = raw.get("technicalSpecifications") or []
    if isinstance(specs, dict):
        specs = [specs]
    if not isinstance(specs, list) or any(not isinstance(s, dict) for s in specs):
        raise SourceFormatError("Некорректные характеристики products")
    groups = raw.get("breadcrumbs") or []
    if not isinstance(groups, list) or not all(isinstance(s, str) for s in groups):
        raise SourceFormatError("Некорректная рубрика products")
    values = dict(
        name=name,
        sku=sku,
        article=raw.get("productCode") or None,
        brand=raw.get("brandName") or None,
        info_url=url or None,
        category_path=groups,
        unit=unit or None,
        price_unit=unit or None,
        price_quantity=1 if unit else None,
        wholesale_price=wholesale,
        retail_price=retail,
        available_quantity=qty,
        price_flags={"price": "numeric" if unit and (wholesale or retail) else "missing"},
        currency="RUB",
        vat_mode="unknown",
    )
    if specs:
        values["param"] = specs
        for spec in specs:
            if spec.get("name") == "Модель" and isinstance(spec.get("value"), str):
                values["model"] = spec["value"]
    return values, dict(
        status=supply,
        warehouse=str(qty) if qty is not None else None,
        delivery=day,
        checked_at=now.isoformat(),
        region=region,
        source="products",
        effective_quantity=str(qty) if supply == "stock" else None if supply == "order" else "0",
    )


def same_listing(xml: dict, product: dict, sku: str) -> bool:
    """Общий идентификатор карточки ВИ из offer/@id и документированной ссылки products."""
    try:
        parts = urlsplit(product.get("siteUrl") or "")
    except ValueError:
        return False
    page = str(xml.get("offer_id") or "")
    brand = str(xml.get("vendor") or "").strip().casefold()
    code = str(xml.get("vendorCode") or "").strip().casefold()
    if corrected := xml_correction(xml):
        if normalized(xml["name"]) != normalized(product.get("name")):
            return False
        code = corrected.casefold()
    other_code = str(product.get("productCode") or "").strip().casefold()
    return bool(
        sku
        and sku == str(product.get("sku")) == str(xml.get("sku"))
        and parts.scheme == "https"
        and parts.netloc in ("www.vseinstrumenti.ru", "vseinstrumenti.ru")
        and parts.path == "/view_goods_by_id_redirect.php"
        and page.isdigit()
        and parse_qs(parts.query).get("id") == [page]
        and brand
        and brand == str(product.get("brandName") or "").strip().casefold()
        and (not code or code == other_code)
    )


def distinct(page):
    """Не публикуем конфликтующие варианты одного SKU в пределах ответа."""
    unique = {}
    for product in page:
        key = str(product.get("sku", ""))
        if not re.fullmatch("[0-9]{1,18}", key):
            raise SourceFormatError("В выдаче products отсутствует корректный SKU")
        if key in unique and unique[key] != product:
            unique[key] = None
        else:
            unique[key] = product
    return unique
