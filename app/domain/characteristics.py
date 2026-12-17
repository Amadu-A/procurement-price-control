# app/domain/characteristics.py
"""Версионируемый словарь характеристик и детерминированное приведение значений."""

import re
from contextvars import ContextVar
from decimal import Decimal
from functools import lru_cache

from app.domain.term_seed import active_data
from app.domain.terms import ExactIndex, key, stable

NUM = re.compile(r"[+-]?\d+(?:[.,]\d+)?")
RANGE = re.compile(r"([+-]?\d+(?:[.,]\d+)?)\s*(?:\.{2,3}|…|[–—-])\s*([+-]?\d+(?:[.,]\d+)?)")
PHYSICAL = {
    "length",
    "mass",
    "pressure",
    "current",
    "time",
    "flow",
    "volume",
    "area",
    "power",
    "temperature",
    "angle",
    "voltage",
    "frequency",
    "coverage_volume",
    "surface_mass",
    "section",
}


def decimal_text(value: Decimal) -> str:
    text = format(value, "f")
    return (text.rstrip("0").rstrip(".") if "." in text else text) if value else "0"


def designation(text: str) -> str:
    def dimension(m):
        return "×".join(decimal_text(Decimal(n.replace(",", "."))) for n in NUM.findall(m[0]))

    return re.sub(
        r"(?<![\w.,])\d+(?:[.,]\d+)?(?:\s*[хХxX×*]\s*\d+(?:[.,]\d+)?)+(?![\w.,]\d)", dimension, text
    )


class Dictionary:
    @classmethod
    def from_snapshot(cls, snapshot):
        return cls(active_data(snapshot), snapshot)

    def __init__(self, data: dict, snapshot=None):
        self.normalized = lru_cache(maxsize=65536)(self._normalized)
        self.data = data
        self.version = data["version"]
        self.revision = (
            snapshot["revision"] if snapshot and "revision" in snapshot else self.version
        )
        self.roles, self.units, self.values = {}, {}, {}
        definitions, links = [], []
        self.definitions = {}
        cfg = data["normalization"]
        for symbol, (family, factor, aliases) in cfg["unit_definitions"].items():
            for alias in (symbol, *aliases):
                if alias in self.units or Decimal(factor) <= 0:
                    raise ValueError(f"Конфликт единицы {alias}")
                self.units[alias] = symbol, family, Decimal(factor)
        for item in data["characteristics"]:
            name = item["name"]
            if (
                not name.strip()
                or name in self.definitions
                or item["value_type"]
                not in {
                    "string",
                    "number",
                    "integer",
                    "literal",
                    "designation",
                    "measurement",
                    "range",
                }
            ):
                raise ValueError(f"Некорректное определение {name}")
            self.definitions[name] = item
            if not snapshot:
                ident = stable("definition", key(name))
                definitions.append(dict(name=name, id=ident, spec=item, area="", source="json"))
                for spelling in set(map(key, item["aliases"])) - {key(name)}:
                    links.append(
                        dict(
                            id=stable("alias", spelling, ident),
                            name=spelling,
                            definition_id=ident,
                            area="",
                            source="json",
                            scope="",
                            role="",
                            relation="alias",
                        )
                    )
            role = item.get("role")
            if role and not item.get("custom_role") and self.roles.setdefault(role, name) != name:
                raise ValueError(f"Конфликт назначения {role}")
            target = item["canonical_unit"]
            if target:
                if target not in item["units"] or any(
                    self.unit(u)[1] != self.unit(target)[1] for u in item["units"]
                ):
                    raise ValueError(f"Несовместимые единицы {name}")
            aliases = {}
            for value, forms in item.get("value_aliases", {}).items():
                for form in [value, *forms]:
                    if aliases.setdefault(key(form), value) != value:
                        raise ValueError(f"Конфликт значений {name}: {form}")
            if aliases:
                self.values[name] = aliases
        if snapshot:
            definitions = [d for d in snapshot["definitions"] if d["status"] == "active"]
            links = [a for a in snapshot["aliases"] if a["status"] == "active"]
        self.index = ExactIndex(definitions, links)
        self.contexts = {k: re.compile(v, re.I) for k, v in cfg["contexts"].items()}
        self.rules = [
            (self.roles[r["role"]], re.compile(r["pattern"], re.I), r.get("unit"), r.get("context"))
            for r in cfg["interpretations"]
        ]

    def unit(self, raw):
        text = str(raw or "").strip()
        return self.units.get(text, (text, "literal:" + text, Decimal(1)))

    def find(self, name, unit="", area=""):
        overrides = self.data["normalization"].get("field_by_unit", {})
        label = overrides.get(key(name), {}).get(self.unit(unit)[0]) or name
        return self.index.find(label, area)

    def describe(self, label, unit="", area=""):
        t = self.find(label, unit, area)
        info = dict(
            name=label,
            original_name=label,
            resolution="original",
            area=area,
            definition_id=None,
            alias_id=None,
            resolution_source="source",
            dictionary_revision=self.revision,
        )
        if t:
            spec = self.definitions[t.name]
            u = self.unit(unit)[0]
            info.update(t.metadata(), name=t.name)
            info["area"] = area
            if t.relation == "general":
                info.update(role=t.role, scope=t.scope)
            elif u and (u not in self.units or u not in spec["units"]):
                info["unit_issue"] = "Единица не подтверждена для характеристики"
        return info

    def _normalized(self, raw_name: str, raw_value: str, raw_unit: str = "", area=""):
        term = self.find(raw_name, raw_unit, area)
        name = term.name if term and term.relation != "general" else None
        # Несохранённые правила и неоднозначные величины остаются доступными вместе с исходным текстом.
        value = raw_value.strip()
        unit = self.unit(raw_unit)[0] or None
        if not name or not value:
            return (
                name or raw_name,
                value,
                unit,
                "Неизвестная характеристика" if not name else "Пустое значение",
            )
        item = self.definitions[name]
        role = item.get("role")
        kind = item["value_type"]
        if raw_unit and raw_unit.strip() not in self.units:
            return name, value, raw_unit.strip(), "Неизвестная единица измерения"
        if unit and unit not in item["units"]:
            return name, value, unit, "Единица не подтверждена для характеристики"
        if kind in {"number", "range", "measurement"} and len(value) <= 100:
            labeled = re.fullmatch(r"(.+?)\s*([а-яА-Яa-zA-Z°][^\s\d]*[²³]?)", value)
            if labeled and self.unit(labeled[2])[0] in item["units"]:
                magnitude, explicit = labeled[1].strip(), self.unit(labeled[2])[0]
                if NUM.fullmatch(magnitude) or RANGE.fullmatch(magnitude):
                    if unit and explicit != unit:
                        return name, value, unit, "Единица в значении отличается от единицы поля"
                    value, unit = magnitude, explicit
            if not unit and (NUM.fullmatch(value) or RANGE.fullmatch(value)):
                unit = item.get("implicit_units", {}).get(key(raw_name)) or item.get(
                    "implicit_unit"
                )
        if key(value) in item.get("missing_size", []):
            return name, value, unit, "Размер в указанной системе не приведён"
        if unit == "дюйм" and item.get("fractional_inches"):
            fraction = re.fullmatch(r"(\d{1,4})/(\d{1,4})", value)
            if fraction and Decimal(fraction[2]):
                value = decimal_text(Decimal(fraction[1]) / Decimal(fraction[2]))
        if (
            item.get("numeric_index")
            and not unit
            and re.fullmatch(r"(?:0|[1-9]\d*)(?:[.,]0+)?", value)
        ):
            return name, decimal_text(Decimal(value.replace(",", "."))), None, None
        span = (
            RANGE.fullmatch(value)
            if len(value) <= 100 and kind in {"range", "measurement", "number"}
            else None
        )
        if span and unit and self.unit(unit)[1] in PHYSICAL:
            lo, hi = (Decimal(part.replace(",", ".")) for part in span.groups())
            if lo > hi:
                return name, value, unit, "Нижняя граница превышает верхнюю"
            target = item["canonical_unit"] or unit
            ratio = self.unit(unit)[2] / self.unit(target)[2]
            return name, decimal_text(lo * ratio) + "–" + decimal_text(hi * ratio), target, None
        if kind == "range":
            return name, value, unit, "Диапазон с двумя границами и единицей не подтверждён"
        scalar = bool(
            unit
            and (self.unit(unit)[1] in PHYSICAL or item.get("numeric_count"))
            and NUM.fullmatch(value)
        )
        if kind in {"number", "integer"} or scalar and kind in {"measurement", "literal"}:
            value = self.values.get(name, {}).get(key(value), value)
            if not NUM.fullmatch(value) and not unit:
                labeled = re.fullmatch(r"([+-]?\d+(?:[.,]\d+)?)\s*([^\d\s].*)", value)
                if labeled and self.unit(labeled[2])[0] in item["units"]:
                    value, unit = labeled[1], self.unit(labeled[2])[0]
            if not NUM.fullmatch(value) or len(value) > 80:
                return (
                    name,
                    raw_value.strip(),
                    unit,
                    "Диапазон или составное значение сохранено дословно",
                )
            n = Decimal(value.replace(",", "."))
            if kind == "integer" and n != n.to_integral_value():
                return name, value, unit, "Требуется целое число"
            if role in {"length", "section", "cores", "diameter", "dn", "pn"} and n < 0:
                return name, value, unit, "Отрицательное значение исходного параметра"
            # DN и PN — номинальные обозначения. Для явно маркированного прохода
            # допускается мм. Давление PN физически выражают в барах только у именованного номинала.
            if role == "dn" and unit == "мм":
                unit = None
            if role == "pn" and unit in {"бар", "МПа"}:
                n *= self.unit(unit)[2] / self.unit("бар")[2]
                unit = None
            if not unit:
                unit = item.get("implicit_units", {}).get(key(raw_name)) or item.get(
                    "implicit_unit"
                )
                if not unit and item["canonical_unit"]:
                    return name, decimal_text(n), None, "Единица числа не указана"
            if unit and item["canonical_unit"]:
                canonical = item["canonical_unit"]
                n *= self.unit(unit)[2] / self.unit(canonical)[2]
                unit = canonical
            value = decimal_text(n)
        elif kind == "designation":
            value = designation(value)
        else:
            value = self.values.get(name, {}).get(key(value), value)
            if role == "steel" and re.fullmatch(
                r"(?:сталь\s+|ст\.?\s*)\d+[а-яa-z\d]*", value, re.I
            ):
                grade = re.sub(r"^(?:сталь\s+|ст\.?\s*)", "", value, flags=re.I).upper()
                value = "Ст." + grade if grade.isdecimal() else grade
            if role == "hose" and (
                match := re.fullmatch(self.data["normalization"]["hose_pattern"], value, re.I)
            ):
                value = "РЗ-ЦХ-" + match["size"]
            if role == "cable_mark":
                value = re.sub(
                    r"(?i)^([АК]?ВВГ)нг(?:\(([АA])\))?[-\s]?(LS)$",
                    lambda m: m[1].upper() + ("нг(А)-LS" if m[2] else "нг-LS"),
                    value,
                )
            if role == "designation":
                value = re.sub(r"(?i)^[mм](?=\d)", "М", value)
                value = re.sub(r"(?<=[\dgG])\s*[хХxX×*]\s*(?=\d)", "×", value)
            if role == "standard":
                if key(raw_name) == "гост" and re.fullmatch(r"\d+(?:[.-]\d+)*", value):
                    value = "ГОСТ " + value
                value = (
                    re.sub(r"(?i)^(гост(?:\s*р)?|din|iso)\s*", lambda m: m[1].upper() + " ", value)
                    .replace("‑", "-")
                    .replace("–", "-")
                )
            if role == "thread":
                value = re.sub(r"^[мmМM]\s*(?=\d)", "М", value)
        return name, value, unit, None

    def fact(self, name, value, unit=None):
        n, v, u, issue = self.normalized(str(name), str(value), str(unit or ""))
        return {"name": n, "value": v, "unit": u}, issue


_snapshot: ContextVar[Dictionary] = ContextVar("characteristic_snapshot")


def install(snapshot: Dictionary):
    """Фиксирует ревизию для текущей задачи, включая её дочерние потоки."""
    return _snapshot.set(snapshot)


def dictionary():
    return _snapshot.get()
