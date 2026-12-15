# app/domain/specification_strategies.py
"""Ограниченные независимые комбинации для повторного поиска без обязательного бренда."""

import re
from decimal import Decimal

from app.domain.characteristics import dictionary, key
from app.domain.specification_candidates import KINDS, token_pattern
from app.domain.specification_evidence import comparable
from app.domain.specification_quantities import display
from app.domain.specification_requirements import source_requirements

# Веса влияют только на поиск. Допустимость определяется заново на каждом предложении.
_DIMENSIONS = {"dn", "thread", "diameter", "length", "cores", "section", "standard", "cable_mark"}
_INCHES = {
    "8": "1/4",
    "10": "3/8",
    "15": "1/2",
    "20": "3/4",
    "25": "1",
    "32": "1 1/4",
    "40": "1 1/2",
}
_FAMILIES = {
    "болт": ("thread length", "standard thread", "standard length", "head thread"),
    "гайка": ("thread standard", "thread execution", "thread", "standard"),
    "шайба": ("diameter standard", "diameter", "standard"),
    "кран": (
        "purpose dn",
        "purpose valve_type",
        "purpose valve_ways",
        "purpose brand",
        "purpose inches",
        "valve_type dn pn",
    ),
    "счетчик воды": ("dn nominal_flow", "dn series", "dn pulse", "dn execution"),
    "фланец": ("dn pn", "dn execution", "dn material"),
    "прокладка": ("dn material", "dn pn", "dn"),
    "фитинг": ("dn pn", "dn", "diameter"),
}
_CABLE = ("cable_mark cores section", "cable_mark", "cores section")
_START = r"(?<![[:alnum:]_])"
_END = r"(?![0-9]|[.,][0-9])"
_X = r"\s*[хx×*]\s*"


def _number(value: str) -> str:
    return re.escape(value).replace(r"\.", "[.,]") + (r"0*" if "." in value else r"(?:[.,]0+)?")


def _feature(role: str, value: str) -> str:
    number = _number(value)
    if role in {"dn", "pn"}:
        return _START + ("(ду|dn)" if role == "dn" else "(ру|pn)") + r"[\s-]*" + number + _END
    if role == "thread":
        return _START + r"[мm]\s*" + re.escape(value.removeprefix("м")) + _END
    if role == "length":
        mm = display(Decimal(value) * 1000)
        return rf"(?:[хx×*]|{_START}(?:l\s*=?|длина)?)[[:space:]]*0*{mm}(?![0-9])"
    if role == "diameter":
        return _START + r"(?:[мmфøдd]\s*|(?=[0-9]+[[:space:]]*мм))" + number + _END
    if role == "cores":
        return _START + number + _X + "[0-9]"
    if role == "section":
        return "[0-9]" + _X + number + _END
    if role == "purpose" and value == "для манометра":
        return _START + "манометр[а]?" + r"(?![а-я])"
    if role == "valve_ways" and value == "3":
        return _START + r"(тр[её]х|3[\s-]*[хx]?)[\s-]*ходов"
    if role == "head" or (role == "execution" and value.startswith("шестигран")):
        return _START + ("шестигр" if value.startswith("шестигр") else re.escape(value))
    if role == "valve_type" and value == "шаровой":
        return _START + r"шар(ов|\.|\s)"
    if role == "inches":
        return rf"(?<![0-9/]){re.escape(value)}(?![0-9/])"
    if role == "cable_mark":
        return _START + re.escape(value.split("нг")[0]) + r"(нг|[\s-]|$)"
    return token_pattern(value)


def expansion(row: dict, facts: list[dict]) -> dict | None:
    """Определяет несколько поисковых срезов, не перебирая подмножества свойств."""
    wanted, kind, _, problem = source_requirements(row, facts)
    if problem and not problem.startswith("Противоречие"):
        return None
    d = dictionary()
    fields = {d.definitions[f["name"]].get("role"): f for f in wanted}
    values = {k: comparable(f)[0] for k, f in fields.items()}
    cable = "cable_mark" in values
    combinations = _CABLE if cable else _FAMILIES.get(kind, ())
    if not combinations:
        return None
    if kind == "кран" and values.get("dn") in _INCHES:
        values["inches"] = _INCHES[values["dn"]]
    if row.get("brand"):
        values["brand"] = key(row["brand"])
    groups = [terms.split() for terms in combinations if set(terms.split()) <= values.keys()]
    if not groups:
        return None
    anchors = list(KINDS.get(kind, (kind,)))
    if cable:
        stem = values["cable_mark"].split("нг")[0]
        anchors = [stem]
        # Сходная марка доступна для ручного сравнения только на стадии поиска.
        if len(stem) < 3:
            return None
        if stem.endswith("ввг"):
            anchors = ["ввг"]
    elif values.get("purpose") == "для манометра":
        anchors = ["манометр"]
    signals = {}
    for role in sorted({k for group in groups for k in group}):
        value = values[role]
        if len(value) > 96 or (role == "length" and not re.fullmatch(r"\d+(?:\.\d+)?", value)):
            return None
        f = fields.get(role)
        properties = []
        if f:
            properties.append({k: f[k] for k in ("name", "value", "unit")})
        if role in {"thread", "diameter"} and kind in {"болт", "гайка", "шайба"}:
            metric = "М" + value.removeprefix("м")
            properties.extend(
                dict(name=n, value=metric) for n in ("Резьба метиза", "Диаметр резьбы", "Резьба")
            )
        signals[role] = dict(
            pattern=_feature(role, value),
            properties=properties,
            weight=5 if role in _DIMENSIONS else 3 if role == "purpose" else 1,
        )
    return dict(anchors=anchors, groups=groups, signals=signals)
