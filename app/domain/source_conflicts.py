# app/domain/source_conflicts.py
"""Смена исполнения под одним ключом. Код остаётся локальным для источника."""

import re
from decimal import Decimal

from app.domain.catalog import normalized

_METRIC = re.compile(
    r"(?<!\w)[мm]\s*(\d+(?:[.,]\d+)?)\s*[xх×*]\s*(\d+(?:[.,]\d+)?)(?![\d.,]\d|[xх×*]\d)"
)


def distinct_size(left: str, right: str) -> bool:
    """Различает явные резьбовые размеры. Уточнение без второго размера не является конфликтом."""

    def measure(name):
        return {
            tuple(Decimal(v.replace(",", ".")) for v in m)
            for m in _METRIC.findall(normalized(name))
        }

    a, b = measure(left), measure(right)
    return len(a) == len(b) == 1 and a != b


def replacement(old: dict, new: dict, differences: dict) -> bool:
    """Отделяет смену изделия от новой цены, тары и редакционного уточнения названия."""
    if differences.keys() - {"unit"}:
        return True
    before, after = old.get("name", ""), new.get("name", "")
    if distinct_size(before, after):
        return True
    if before and after and before != after:

        def words(text):
            return set(re.findall(r"\w{2,}", text))

        return not (words(before) & words(after)) and not any(
            old.get(k) and old[k] == new.get(k) for k in ("mpn", "article", "model")
        )
    return False
