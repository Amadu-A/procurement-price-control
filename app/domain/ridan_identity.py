# app/domain/ridan_identity.py
"""Сверка Ридан по собственному коду заказа. Кроссы и состав комплектов сюда не входят."""

import re
from collections import defaultdict
from decimal import Decimal

from app.domain.catalog import normalized
from app.domain.catalog_characteristics import raw_parameters
from app.domain.characteristics import NUM, RANGE, designation, dictionary
from app.domain.product_identity import Evidence, decision
from app.domain.terms import area_for

_DASHES = str.maketrans("‐‑–—−", "-----")
_BRANDS = {"ридан", "ridan"}
_VENDOR = re.compile(r"\b(?:ридан|ridan)\b")
_REFERENCE = re.compile(r"\b(?:для|аналог\w*|совместим\w*|замен\w*|взамен|вместо|подходит)\b")
# Дополняем штатную матрицу только сопоставимыми техническими полями.
# Общий текст серии, коммерческие условия и габариты упаковки в неё не входят.
_TECHNICAL = {
    "Мощность",
    "Входное напряжение",
    "Выходное напряжение",
    "Номинальный выходной ток",
    "Ток перегрузки",
    "Тормозной ключ",
    "Дроссель",
    "Высота",
    "Ширина",
    "Глубина",
    "Степень защиты",
    "Панель управления",
    "Рабочая температура",
    "Максимальная длина моторного кабеля",
    "Перегрузочная способность",
    "Присоединительная резьба",
    "Диапазон регулирования температуры",
    "Тип датчика",
    "Хладагент",
    "Условный проход",
    "Номинальное давление",
    "Материал",
    "Материал корпуса",
    "Длина",
    "Количество полюсов",
    "Напряжение питания",
}


def code(value: str | None) -> str:
    """Сохраняем ведущие нули, разделители, индексы и знак плюс."""
    return normalized(value).translate(_DASHES)


def _brand(values: dict) -> bool:
    if brand := normalized(values.get("brand")):
        return brand in _BRANDS
    if maker := normalized(values.get("manufacturer")):
        return bool(_VENDOR.search(maker))
    title = _REFERENCE.split(normalized(values.get("name")), maxsplit=1)[0]
    return bool(_VENDOR.search(title))


def _properties(values: dict) -> dict:
    d = dictionary()
    area = area_for(values.get("name"))
    result = defaultdict(set)
    for label, raw, unit in raw_parameters({"param": values.get("param")}):
        term = d.find(label, unit, area)
        if not term or term.relation not in {"canonical", "alias"} or term.name not in _TECHNICAL:
            continue
        name, value, symbol, issue = d.normalized(label, raw.replace("−", "-"), unit, area)
        if issue:
            continue
        _, dimension, scale = d.unit(symbol)
        if span := RANGE.fullmatch(value):
            parts = tuple(Decimal(n.replace(",", ".")) * scale for n in span.groups())
        elif NUM.fullmatch(value):
            parts = (Decimal(value.replace(",", ".")) * scale,)
        else:
            parts = (normalized(designation(value)),)
        result[term.id, term.role, term.scope, name, dimension, len(parts)].add(parts)
    return result


def incompatibility(own: dict, other: dict) -> str | None:
    """Проверяем каждое чужое предложение до закрепления новой строки за карточкой."""
    full = code(own.get("mpn"))
    if not full or full != code(other.get("mpn") or other.get("article")):
        return "mpn"
    if not _brand(own) or not _brand(other):
        return "brand"
    if own.get("configuration_key") or other.get("configuration_key"):
        return "ambiguous_execution"
    # Дистрибьютор может записать сам код заказа в колонку модели.
    model = code(other.get("model"))
    left = dict(own, brand="Ридан", mpn=full, model=code(own.get("model")))
    right = dict(other, brand="Ридан", mpn=full, model=None if model == full else model)
    result = decision(Evidence.from_values(left, 1), Evidence.from_values(right, 2), full, True)
    if result != "match":
        return result
    ours, theirs = _properties(own), _properties(other)
    for key in sorted(ours.keys() & theirs.keys()):
        if ours[key].isdisjoint(theirs[key]):
            return "parameter:" + key[3]
    return None
