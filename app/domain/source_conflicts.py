# app/domain/source_conflicts.py
"""Смена исполнения под одним ключом. Код остаётся локальным для источника."""

import re
from collections.abc import Mapping
from decimal import Decimal

from app.domain.catalog import normalized

_METRIC = re.compile(
    r"(?<!\w)[мm]\s*(\d+(?:[.,]\d+)?)\s*[xх×*]\s*(\d+(?:[.,]\d+)?)(?![\d.,]\d|[xх×*]\d)"
)


_NOMINAL = re.compile(
    r"(?<![\w./-])(?P<label>pn|ру|dn|ду)\s*[-–]?\s*"
    r"(?P<number>\d{1,9}(?:[.,]\d{1,5})?)"
    r"(?:\s*(?P<unit>мпа|mpa|кпа|kpa|бар|bar|мм|mm))?"
    r"(?![\w]|[.,]\d|\s*[/×хx*–-]\s*\d)"
)
_REFERENCE = re.compile(
    r"\b(?:для|под|в комплекте с|совместим\w* с)\s+"
    r"(?:[а-я]+\s+){0,2}(?:кран|клапан|затвор|задвижк|сч[её]тчик|труб|фланц|фланец)\w*\b"
)
_FACTORS = {"мпа": Decimal(10), "mpa": Decimal(10), "кпа": Decimal(".01"), "kpa": Decimal(".01")}


def _nominals(name: str) -> dict[str, set[Decimal]]:
    """Дн — наружный диаметр. Рабочее давление не является PN."""
    result = {}
    for match in _NOMINAL.finditer(_REFERENCE.split(normalized(name), maxsplit=1)[0]):
        kind = "dn" if match["label"] in ("dn", "ду") else "pn"
        unit = match["unit"]
        if unit and ((unit in ("мм", "mm")) != (kind == "dn")):
            continue
        value = Decimal(match["number"].replace(",", ".")) * _FACTORS.get(unit, 1)
        result.setdefault(kind, set()).add(value)
    return result


_LENGTH = {"мм": 1, "см": 10, "м": 1000}
_MEASURES = {
    "номинальный диаметр (условный проход)": ("dn", {"мм": 1, "": 1}),
    "номинальный диаметр (dn)": ("dn", {"мм": 1, "": 1}),
    "условный проход": ("dn", {"мм": 1, "": 1}),
    "номинальное давление (pn)": ("pn", {"бар": 1, "мпа": 10, "bar": 1}),
    "номинальное давление": ("pn", {"бар": 1, "мпа": 10, "bar": 1}),
    "мощность": ("power", {"вт": 1, "квт": 1000}),
    "ширина": ("width", _LENGTH),
    "глубина": ("depth", _LENGTH),
    "длина": ("length", _LENGTH),
}
_FIELDS = {name for name, _ in _MEASURES.values()}


def identity_measures(values: Mapping) -> dict[str, str]:
    """Только однозначные собственные параметры из строки, без сводки и подсказок модели."""
    recorded = {
        "_own_" + k: values["_own_" + k]
        for k in _FIELDS
        if re.fullmatch(r"\d+(?:\.\d+)?", str(values.get("_own_" + k)))
    }
    raw = values.get("param")
    if not isinstance(raw, list):
        return recorded
    found = {}
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        spec = _MEASURES.get(normalized(entry.get("name")))
        if not spec:
            continue
        role, units = spec
        scale = units.get(normalized(entry.get("unit")))
        number = str(entry.get("value")).strip().replace(",", ".")
        if scale and re.fullmatch(r"\d{1,8}(?:\.\d{1,8})?", number) and Decimal(number) > 0:
            found.setdefault(role, set()).add(Decimal(number) * scale)
    return {
        **recorded,
        **{"_own_" + k: format(min(v).normalize(), "f") for k, v in found.items() if len(v) == 1},
    }


def measure_conflict(a: Mapping, b: Mapping) -> str | None:
    """Сравниваем только соизмеримые поля и заявленные в названии PN и DN."""
    for k in ("power", "width", "depth", "length"):
        if a.get("_own_" + k) and b.get("_own_" + k) and a["_own_" + k] != b["_own_" + k]:
            return k
    left, right = _nominals(a.get("name", "")), _nominals(b.get("name", ""))
    for data, fields in ((a, left), (b, right)):
        for k in ("pn", "dn"):
            if data.get("_own_" + k):
                fields.setdefault(k, set()).add(Decimal(data["_own_" + k]))
    return _compare(left, right)


def _compare(a: dict, b: dict) -> str | None:
    for k in ("pn", "dn"):
        if k not in a or k not in b or len(a[k]) != 1 or len(b[k]) != 1 or a[k] == b[k]:
            continue
        # В поставке после PN встречается длинный код заказа. Не приписываем
        # изделию такое давление и воздерживаемся от автоматической склейки.
        if k == "pn" and max(a[k] | b[k]) >= 100000:
            return "ambiguous_pn"
        return k
    return None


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
    if distinct_size(before, after) or measure_conflict(old, new):
        return True
    if before and after and before != after:

        def words(text):
            return set(re.findall(r"\w{2,}", text))

        return not (words(before) & words(after)) and not any(
            old.get(k) and old[k] == new.get(k) for k in ("mpn", "article", "model")
        )
    return False
