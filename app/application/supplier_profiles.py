# app/application/supplier_profiles.py
"""Воспроизводимые настройки известного формата кабинета ВсеИнструменты.ру."""

from copy import deepcopy
from urllib.parse import urlsplit

VI_HOST = "www.vseinstrumenti.ru"
VI_EXPORT = "export.vseinstrumenti.ru"
VI_PATH = "/user/price-list/"
VI_PROFILE = {
    "sheets": [
        "Инструмент и техника",
        "Крепеж, Сантехника, Электрика",
        "Расходка",
        "Ручной инструмент",
    ],
    "header_row": 9,
    "header_end_row": 9,
    "date_cell": "A3",
    "key_field": "item_code",
    "columns": {
        "category": "Рубрика в каталоге",
        "subcategory": "Рубрика в каталоге",
        "item_code": "Код для заказа",
        "name": "Наименование товара",
        "brand": "Бренд",
        "listed_price": "Продажная цена МСК, руб",
        "available_quantity": "В наличии",
        "lead_time_days": "Срок поставки, дни",
        "info_url": "Посмотреть на сайте",
    },
    "column_positions": {"category": "A", "subcategory": "B"},
    "ignored_columns": ["I", "J", "K"],
    "categories": {
        "mode": "columns",
        "columns": ["category", "subcategory"],
        "skip_category_only": True,
    },
    "notes_sheet": "Пояснения",
    "price_region": "Москва",
    "commercial": {"currency": "RUB", "vat_mode": "unknown"},
}


def vi_cabinet(url: str | None) -> bool:
    """Проверяет точный HTTPS-адрес постоянной публикации поставщика."""
    if not url:
        return False
    parts = urlsplit(url)
    return (
        parts.scheme == "https"
        and parts.netloc.lower() in {VI_HOST, VI_HOST + ":443"}
        and parts.path.rstrip("/") == VI_PATH.rstrip("/")
    )


def source_profile(url: str | None, config: dict) -> dict:
    """Добавляет отсутствующие параметры формата, сохраняя частные настройки серии."""
    if not vi_cabinet(url):
        return config
    merged = deepcopy(VI_PROFILE)
    for k, value in config.items():
        if isinstance(merged.get(k), dict) and isinstance(value, dict):
            merged[k].update(value)
        else:
            merged[k] = value
    merged["allowed_hosts"] = list(
        dict.fromkeys([*merged.get("allowed_hosts", []), VI_HOST, VI_EXPORT])
    )
    return merged
