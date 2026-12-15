# app/domain/specification_decisions.py
"""Технические основания и отдельный допуск справочной цены для предварительного бюджета."""

from decimal import Decimal, InvalidOperation

from app.domain.characteristics import dictionary
from app.domain.specification_evidence import comparable, interpreted
from app.domain.specification_requirements import core_roles


def mapper_issues(row: dict, mapped: dict | None) -> list[str]:
    """Сопоставление 1С не меняет исходные требования, даже при ручном выборе."""

    def values(text):
        result = {}
        for fact, _ in interpreted(text, text):
            role = dictionary().definitions[fact["name"]].get("role")
            if role in {
                "type",
                "standard",
                "thread",
                "length",
                "dn",
                "pn",
                "diameter",
                "cores",
                "section",
                "cable_mark",
                "strength",
            }:
                result.setdefault(fact["name"], set()).add(comparable(fact))
        return result

    name = (mapped or {}).get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 4096:
        return []
    source, target = values(row["name"]), values(name)

    def label(options):
        return ", ".join(" ".join(x for x in pair if x) for pair in sorted(options)).upper()

    return [
        f"Расхождение с 1С. {n} в спецификации {label(source[n])}, в 1С {label(target[n])}"
        for n in sorted(source.keys() & target.keys())
        if source[n].isdisjoint(target[n])
    ]


def pressure_discrepancy(expected: tuple, actual: set) -> bool:
    """Расхождение PN допустимо для ориентира только при отсутствии меньшего PN."""
    if expected not in actual or len(actual) < 2:
        return False
    try:
        return all(u == expected[1] and Decimal(v) >= Decimal(expected[0]) for v, u in actual)
    except InvalidOperation:
        return False


def eligibility(kind, req, confirmed, conflicts, unresolved, issues, missing, source):
    """Белый список исключений для оценки. Не меняет критерии закупочного подбора."""
    core = core_roles(kind)
    allowed = set()
    if source and source.startswith("Противоречие") and "standard" in confirmed:
        allowed.add("accuracy")
    elif source:
        return False
    if "pn_sources" in issues:
        allowed.add("pn_sources")
        if kind == "кран":
            core = core - {"pn"}
    if not core or not core <= confirmed or unresolved or issues - allowed:
        return False
    if conflicts and not issues:
        return False
    # Рисунок, комплектность, марка, размеры и функциональное назначение обязательны.
    if missing - {
        "fit",
        "accuracy",
        "execution_number",
        "coating",
        "steel",
        "valve_ways",
        "pitch",
        "material_group",
        "strength",
    }:
        return False
    if "purpose" in req and "purpose" not in confirmed:
        return False
    return True


def details(wanted, evidence, confirmed, conflicts, source, eligible, status):
    d = dictionary()
    accepted = status in ("exact", "preliminary")
    return dict(
        pricing_eligibility="automatic"
        if accepted
        else "reference_only"
        if eligible
        else "excluded",
        requires_confirmation=status != "exact",
        order_allowed=status == "exact",
        confirmed_characteristics=[
            {k: f[k] for k in ("name", "value", "unit")}
            for f in wanted
            if (d.definitions[f["name"]].get("role") or f["name"]) in confirmed
        ],
        conflicting_characteristics=conflicts,
        source_conflicts=[source] if source else [],
        evidence=evidence,
    )
