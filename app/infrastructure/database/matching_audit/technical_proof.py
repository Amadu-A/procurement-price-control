# app/infrastructure/database/matching_audit/technical_proof.py
"""Свидетельства отдельной строки. Никаких полей объединённой карточки и сетевых вызовов."""

import re
from collections import defaultdict
from contextvars import copy_context
from decimal import Decimal
from functools import cache

from app.domain.catalog import normalized
from app.domain.catalog_characteristics import raw_parameters
from app.domain.catalog_enrichment import input_hash
from app.domain.catalog_text import literal_facts
from app.domain.characteristics import NUM, RANGE, Dictionary, decimal_text, dictionary, install
from app.domain.term_seed import seed
from app.domain.terms import area_for

# Только величины с определённым назначением. Различаем выход, вход, номинал и максимум.
_NUMERIC = {
    "Условный проход",
    "Номинальное давление",
    "Длина",
    "Длина кабеля",
    "Диаметр",
    "Внутренний диаметр",
    "Наружный диаметр",
    "Диаметр изолируемой трубы",
    "Ширина",
    "Высота",
    "Толщина",
    "Толщина теплоизоляции",
    "Толщина стенки",
    "Глубина",
    "Напряжение",
    "Напряжение питания",
    "Входное напряжение",
    "Количество полюсов",
    "Количество жил",
    "Сечение жилы кабеля",
    "Мощность",
    "Мощность двигателя",
    "Выходная мощность",
    "Номинальный ток",
    "Номинальный выходной ток",
    "Ток",
}
_COUNT = {"Условный проход", "Номинальное давление", "Количество жил", "Количество полюсов"}
_DIMENSIONS = re.compile("проход|диаметр|толщина|высота|глубина|размер|длина|ширина|сечение", re.I)
_MATERIALS = {"латунь", "бронза", "сталь", "чугун", "медь", "алюминий", "полипропилен", "пвх"}
_LIMIT = re.compile(r"^(<=|>=|≤|≥|<|>|=)\s*(.*)$")
_REFERENCE = re.compile(r"\b(?:для|кроме|до|от|под|свыше|менее|более)\s*$", re.I)
_EXPLICIT = re.compile(
    r"(?<!\w)(?P<label>DN|Ду|PN|Ру|Ø|диаметр|толщина|длина|ширина|высота|глубина|"
    r"мощность|номинальный ток|напряжение|число полюсов|количество полюсов)"
    r"\s*[:=]?\s*(?P<value>(?:<=|>=|≤|≥|<|>)?\s*\d+(?:[.,]\d+)?"
    r"(?:\s*(?:…|\.\.|–|—|-)\s*\d+(?:[.,]\d+)?)?)"
    r"(?:\s*(?P<unit>мм|см|мпа|м|бар|а|в|квт|вт))?(?![\w/×]|[.,]\d|\s*[/×])",
    re.I,
)
_LABELS = {
    "dn": "Условный проход",
    "ду": "Условный проход",
    "pn": "Номинальное давление",
    "ру": "Номинальное давление",
    "ø": "Диаметр",
    "число полюсов": "Количество полюсов",
}
_UNITS = {"мпа": "МПа", "в": "В", "а": "А", "квт": "кВт", "вт": "Вт"}


@cache
def _offline() -> Dictionary:
    return Dictionary.from_snapshot(seed())


def _title(text: str):
    """Только явные обозначения самого изделия с указанием исходной цитаты."""
    head = re.split(r"\s+(?:для|под|совместим\w*|с приводом)\s+", text, maxsplit=1, flags=re.I)[0]
    for m in _EXPLICIT.finditer(head):
        if _REFERENCE.search(head[: m.start()]):
            continue
        label = m["label"].casefold()
        unit = (m["unit"] or "").casefold()
        yield _LABELS.get(label, label.capitalize()), m["value"], _UNITS.get(unit, unit), m[0]
    for f in literal_facts(head):
        if f["name"] not in _NUMERIC | {"Материал"}:
            continue
        start = head.index(f["evidence"])
        if _REFERENCE.search(head[:start]) or re.search(r"[≤≥<>–—…]\s*$", head[:start]):
            continue
        yield f["name"], f["value"], f["unit"] or "", f["evidence"]


def _canonical(d: Dictionary, area: str, name: str, value: str, unit: str):
    """Конвертирует только соизмеримые величины и сохраняет границы интервала."""
    op = ""
    if m := _LIMIT.fullmatch(value.strip()):
        op = {"<=": "≤", ">=": "≥", "=": ""}.get(m[1], m[1])
        value = m[2]
    n, v, u, issue = d.normalized(name, value, unit, area)
    if issue:
        return None
    if n == "Материал":
        return (n, "", normalized(v)) if normalized(v) in _MATERIALS else None
    if n in {"Размеры", "Размер"} and re.fullmatch(
        r"\d+(?:[.,]\d+)?(?:\s*[xх×]\s*\d+(?:[.,]\d+)?){1,2}", v, re.I
    ):
        # Оси не переставляем. Разные записи без подписанных осей требуют проверки.
        return n, u or "", op + re.sub(r"\s*[xх×]\s*", "×", v, flags=re.I)
    if n not in _NUMERIC or not u and n not in _COUNT:
        return None
    if NUM.fullmatch(v):
        numbers = (v,)
    elif not op and (span := RANGE.fullmatch(v)):
        numbers = span.groups()
    else:
        return None
    if n in _COUNT and u == "шт":
        u = None
    scale = Decimal(1)
    if u:
        _, family, factor = d.unit(u)
        target = {"power": "Вт", "voltage": "В", "length": "мм", "current": "А"}.get(family)
        if target and d.unit(target)[1] == family:
            scale, u = factor / d.unit(target)[2], target
    return (
        n,
        u or "",
        op
        + "–".join(decimal_text(Decimal(number.replace(",", ".")) * scale) for number in numbers),
    )


def _technical(row: dict, facts: dict) -> dict:
    d = dictionary()
    raw = row.get("original_payload") or {}
    area = area_for(facts.get("name", ""))
    fields = defaultdict(set)
    quotes = []
    additional = set()
    params = {}
    for label, value, unit in raw_parameters(raw):
        params.setdefault(label, set()).add((value, unit))

    def observe(label, value, unit, origin, quote):
        result = _canonical(d, area, label, value, unit)
        if result:
            n, u, v = result
            fields[n, u].add(v)
            quotes.append([origin, quote, n, v, u])
        elif origin == "price_list_items" and label not in ("unit", "Единица измерения"):
            # Неизвестный параметр блокирует вывод о равенстве, но сам не доказывает конфликт.
            additional.add((normalized(label), normalized(value), unit))

    for label, pairs in params.items():
        for value, unit in sorted(pairs):
            observe(label, value, unit, "price_list_items", f"{label} {value} {unit}".strip())
    for key in ("name", "size", "technical_characteristics", "variant", "configuration"):
        if facts.get(key):
            for label, value, unit, quote in _title(facts[key]):
                observe(label, value, unit, key, quote)
    values = [[n, u, sorted(v)] for (n, u), v in sorted(fields.items())]
    return {
        "measures": values,
        "additional_parameters": sorted(additional),
        "quotes": quotes,
        "dimensions": "; ".join(
            f"{n} {'/'.join(v)} {u}".strip() for n, u, v in values if _DIMENSIONS.search(n)
        ),
        "dictionary_revision": d.revision,
    }


def technical(row: dict, facts: dict) -> dict:
    """Рабочая ревизия из контекста, для автономной проверки — локальный снимок."""
    try:
        dictionary()
    except LookupError:
        ctx = copy_context()
        ctx.run(install, _offline())
        return ctx.run(_technical, row, facts)
    return _technical(row, facts)


def check_quotes(row: dict) -> list:
    """У VLM сверяем принадлежность, вход и цитату. Даже валидная цитата не доказывает тождество."""
    src = row.get("characteristic_extraction") or {}
    fields = src.get("input") or {}
    own = (
        not src.get("stale")
        and not src.get("incomplete")
        and all(
            str(src.get(k)) == str(row.get(k if k != "offer_id" else "id"))
            for k in ("offer_id", "supplier_id", "source_id")
        )
        and fields.get("name") == row.get("original_name")
        and src.get("hash") == input_hash({k: v for k, v in fields.items() if k != "catalog_name"})
    )
    verified = []
    for fact in src.get("facts") or []:
        if fact.get("origin") != "vlm":
            continue
        quote = fact.get("evidence")
        field = next(
            (
                k
                for k in ("name", "article", "brand", "manufacturer", "mpn", "description")
                if own and quote and quote in (fields.get(k) or "")
            ),
            None,
        )
        verified.append([fact.get("name"), quote, field])
    return verified


def _ends(value: str) -> tuple:
    """При равных границах максимум нижних и минимум верхних должны выбрать открытую."""
    if value.startswith((">", "≥")):
        return (Decimal(value[1:]), value[0] == ">"), (Decimal("Infinity"), False)
    if value.startswith(("<", "≤")):
        return (Decimal("-Infinity"), False), (Decimal(value[1:]), value[0] == "≤")
    lo, _, hi = value.partition("–")
    return (Decimal(lo), False), (Decimal(hi or lo), True)


def compare_measures(rows: list[dict]) -> tuple[list[str], list[str]]:
    """Общая граница по всем строкам выявляет также конфликт A и C при неполном B."""
    data = defaultdict(set)
    uncertain = set()
    for row in rows:
        for name, unit, values in row["measures"]:
            if len(values) == 1:
                data[name, unit].add(values[0])
            else:
                uncertain.add(name)
    hard = []
    for (name, unit), values in sorted(data.items()):
        if len(values) < 2:
            continue
        if name in {"Размер", "Размеры"}:
            uncertain.add(name)
            continue
        if name != "Материал":
            bounds = [_ends(v) for v in values]
            lower = max(lo for lo, _ in bounds)
            upper = min(hi for _, hi in bounds)
            if lower[0] < upper[0] or lower[0] == upper[0] and not lower[1] and upper[1]:
                uncertain.add(name)
                continue
        hard.append(f"{name} {unit}".strip())
    return hard, sorted(uncertain)
