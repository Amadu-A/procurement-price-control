# app/domain/completeness.py
"""Полнота обновления относительно принятого прайса."""

from decimal import Decimal

_MIN_CATALOG = Decimal("0.80")
_MIN_GROUPS = Decimal("0.75")
_MAX_PRICE_COVERAGE_LOSS = Decimal("0.10")


def issues(current: dict, baseline: dict, config: dict, retained: dict[str, int]) -> list[str]:
    ratio = Decimal(str(config.get("min_catalog_ratio", _MIN_CATALOG)))
    reasons = []
    for key, label in (
        ("product_rows", "товарных строк"),
        ("unique_ens", "уникальных ЕНС"),
        ("unique_items", "уникальных кодов"),
        ("unique_jde", "уникальных JDE"),
    ):
        old, new = baseline.get(key), current.get(key)
        if old and new is not None and min(new, retained.get(key, new)) < old * ratio:
            reasons.append(f"Сократилось количество {label} в действующем каталоге")
    for field in ("directions", "categories", "subcategory_paths"):
        old, new = baseline.get(field), current.get(field)
        if old and new is not None and new < old * _MIN_GROUPS:
            reasons.append("Пропала значительная доля исходных товарных групп")
            break
    if baseline.get("product_rows") and current.get("product_rows"):
        old = Decimal(baseline.get("priced_rows", 0)) / baseline["product_rows"]
        new = Decimal(current.get("priced_rows", 0)) / current["product_rows"]
        if old - new > _MAX_PRICE_COVERAGE_LOSS:
            reasons.append("Существенно снизилась доля строк с числовой ценой")
    return reasons
