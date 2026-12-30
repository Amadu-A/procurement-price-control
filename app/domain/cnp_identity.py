# app/domain/cnp_identity.py
"""Сверка оборудования CNP с другими прайсами по собственному полному обозначению."""

import re
from collections import defaultdict
from decimal import Decimal

from app.domain.catalog import normalized
from app.domain.catalog_characteristics import raw_parameters
from app.domain.characteristics import NUM, RANGE, decimal_text, dictionary
from app.domain.product_identity import CodeIndex, Evidence, decision
from app.domain.terms import area_for

_DASHES = str.maketrans("‐‑–—−", "-----")


def code(value: str | None) -> str:
    """Без потери суффиксов, знаков исполнения, разделителей и ведущих нулей."""
    return normalized(value).translate(_DASHES)


def designation(values: dict) -> str:
    """Один полный код. Артикул нельзя сокращать до общей модели соседних колонок."""
    return code(values.get("article") or values.get("model"))


def peers(codes: set[str], records: dict) -> dict:
    """Отбираем упоминания только в чужих прайсах. Коды комплектующих не связывают насосы."""
    index = CodeIndex(codes)
    found = defaultdict(set)
    for pid, rows in records.items():
        for values in rows:
            explicit = {code(values.get(k)) for k in ("article", "mpn", "model")}
            mentioned = index.mentions(code(values.get("name")))
            for match in (explicit & codes) | {k for k, strong in mentioned.items() if strong}:
                found[match].add(pid)
    return found


def _properties(values: dict) -> dict:
    """Одноимённые роли по активному словарю. Общие пределы серии в param не входят."""
    d = dictionary()
    area = area_for(values.get("name"))
    facts = defaultdict(set)
    for label, raw, unit in raw_parameters(values):
        term = d.find(label, unit, area)
        if not term or term.relation not in {"canonical", "alias"}:
            continue
        name, value, symbol, issue = d.normalized(label, raw, unit, area)
        if issue or name in {"Артикул", "Модель", "Бренд", "Цвет"}:
            continue
        # Один диапазон и точечное значение имеют разный смысл. Не смешиваем
        # мощность отдельного двигателя, мощность насоса и мощность станции.
        _, kind, scale = d.unit(symbol)
        text = value.replace("−", "-")
        if span := RANGE.fullmatch(text):
            val = tuple(decimal_text(Decimal(n.replace(",", ".")) * scale) for n in span.groups())
        elif NUM.fullmatch(text):
            val = (decimal_text(Decimal(text.replace(",", ".")) * scale),)
        else:
            val = (normalized(value),)
        facts[term.id, term.role, term.scope, name, kind, len(val)].add(val)
    return facts


def incompatibility(own: dict, other: dict, full: str) -> str | None:
    """Общая проверка по коду и дополнительное вето подтверждённых свойств."""
    if other.get("mpn") and code(other["mpn"]) != full:
        return "mpn"
    if other.get("model") and code(other["model"]) == full:
        # В чужом прайсе полный артикул бывает записан в колонке «Модель».
        other = dict(other, model=None)
    if other.get("article") and code(other["article"]) != full and not other.get("mpn"):
        return "supplier_article"
    brand = code(own.get("brand"))
    if brand and not (
        brand in {code(other.get(k)) for k in ("brand", "manufacturer")}
        or re.search(rf"(?<!\w){re.escape(brand)}(?!\w)", normalized(other.get("name")))
    ):
        return "brand"
    result = decision(Evidence.from_values(own, 1), Evidence.from_values(other, 2), full, True)
    if result != "match":
        return result
    ours, theirs = _properties(own), _properties(other)
    for key in sorted(ours.keys() & theirs.keys()):
        if ours[key] != theirs[key]:
            return "parameter:" + key[3]
    return None
