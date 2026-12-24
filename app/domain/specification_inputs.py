# app/domain/specification_inputs.py
"""Единый список доказанных свойств и его проекции для локального подбора."""

import re
from collections.abc import Iterable
from contextvars import ContextVar

from app.domain.catalog_dimensions import title_requirements
from app.domain.characteristics import dictionary, key
from app.domain.energy_request import request as energy_request
from app.domain.kpsr_request import request as valve_request
from app.domain.specification_characteristic_matching import essentials, product_type
from app.domain.specification_evidence import comparable, parsed_fields
from app.domain.specification_facts import literal_facts
from app.domain.specification_grounding import SOURCES, literal, source_field
from app.domain.specification_measurements import measurements
from app.domain.specification_profiles import KINDS, LABELS, UNITS, profile
from app.domain.specification_technical import FAMILIES, requirements, technical_family
from app.domain.structured_matching import comparison_input
from app.domain.terms import area_for
from app.domain.valve_requirements import requested

_area = ContextVar("term_area", default="")

PROJECT_RULE = re.compile(
    r"без замен\w*|без аналог\w*|по чертеж\w*|по проект\w*|только данн\w*|не допуска\w*|"
    r"или аналог\w*|допускается замен\w*|изготов(?:ить|ление) по месту",
    re.I,
)

TECH_LABELS = {
    "тип": "Тип изделия",
    "ось в": "Высота",
    "ось ш": "Ширина",
    "ось г": "Глубина",
    "ось д": "Длина",
    "защита": "Степень защиты",
    "цвет RAL": "Цвет",
    "климат": "Климатическое исполнение",
    "двери": "Количество дверей",
    "замок": "Дверной замок",
    "сечение": "Сечение жилы кабеля",
    "жилы": "Количество жил",
    "полюса": "Количество полюсов",
    "кривая": "Характеристика срабатывания",
}
PREFIX = {">=": "≥", "<=": "≤", "~": "ориент. ", "about_range": "ориент. ", ">": ">", "<": "<"}
TEXT_ONLY = "Текстовый поиск. Для строгого сравнения не установлена однозначная роль или единица."
APPROXIMATE = "Ориентировочная величина не задаёт точной границы для сравнения."


def display(value: str, unit: str | None, op: str) -> str:
    if op in ("range", "about_range", "one_of"):
        value = value.replace("|", "/" if op == "one_of" else "–")
    if unit and re.fullmatch(r"\d+\.\d+", value):
        value = value.replace(".", ",")
    return " ".join(filter(None, (PREFIX.get(op, "") + value, unit)))


def characteristic(
    label: str,
    value: str,
    evidence: str,
    *,
    origin: str,
    source: str = "Caption",
    unit: str | None = None,
    role: str = "",
    operator: str = "=",
    scope: str = "",
    compare: bool = False,
    limitation: str = "",
    resolved: dict | None = None,
) -> dict:
    link = resolved or dictionary().describe(label, unit, _area.get())
    name, resolution = link["name"], link["resolution"]
    if link.get("unit_issue") and origin == "vlm":
        compare = False
        limitation = link["unit_issue"]
    spec = dictionary().definitions.get(name, {})
    scope = scope or link.get("scope", "")
    role = role or link.get("role", "")
    if not scope and name == "Толщина стали":
        scope = "сталь"
    if not role:
        role = (
            key(label).split()[0]
            if scope or resolution == "general"
            else spec.get("role") or key(name)
        )
    return dict(
        name=name,
        original_name=label,
        resolution=resolution,
        **{
            k: link.get(k)
            for k in (
                "definition_id",
                "alias_id",
                "resolution_source",
                "area",
                "dictionary_revision",
            )
        },
        role=role,
        scope=scope,
        value=str(value),
        unit=unit,
        operator=operator,
        evidence=evidence,
        origin=origin,
        source=source,
        display_value=display(str(value), unit, operator),
        usage=["search", "comparison"] if compare else ["search"],
        limitation=limitation or (None if compare else TEXT_ONLY),
    )


def technical_fact(f: dict) -> dict:
    role, value, quote = f["role"], f["value"], f["evidence"]
    name = f.get("label") or TECH_LABELS.get(role, role[:1].upper() + role[1:])
    scope = f.get("scope", "")
    if scope:
        name = {"рама": "Толщина рамы", "сталь": "Толщина стали"}[scope]
    if role == "тип":
        if fragment := re.search(FAMILIES[value][0] + r"\w*", quote, re.I):
            value = quote = fragment[0]
    elif role == "цвет RAL":
        value = quote
    elif role == "защита":
        value = "IP" + value
    elif role == "климат":
        value = quote
    elif role == "присоединение":
        value = {"правого": "правое", "левого": "левое"}.get(value, value)
    approx = f["operator"] in ("~", "about_range")
    return characteristic(
        name,
        value,
        quote,
        origin="technical",
        unit=f["unit"],
        role=role,
        operator=f["operator"],
        scope=scope,
        compare=not approx and not role.endswith(" цепи"),
        limitation=APPROXIMATE if approx else "",
    )


def profile_facts(row: dict, custom: dict, technical: bool, literals: list) -> Iterable[dict]:
    for k, v in custom.items():
        field = "note" if k == "country" and key(v) in key(row.get("note") or "") else "name"
        line = row[field]
        match = re.search(re.escape(v), line, re.I)
        quote = match[0] if match else line
        label = LABELS.get(k, k)
        if k == "kind" and technical:
            # Поиск по семейству детали дополняет техническую ветвь. Это не второй тип изделия.
            pattern = next((p for kind, p in KINDS if kind == v), None)
            trigger = pattern.search(line.casefold()) if pattern else None
            if trigger:
                end = re.match(r"\w*", line[trigger.end() :]).end()
                v = quote = line[trigger.start() : trigger.end() + end]
                label = "Признак профиля"
        elif k == "kind" and v != "сборка":
            if prefix := next((f for f in literals if f["name"] == label), None):
                v = quote = prefix["evidence"]
        if k == "kind" and v == "сборка":
            # Имя поискового профиля не является типом товара.
            label = "Исполнение по схеме"
            match = re.search(r"в соответствии со схемой|по схем[еы]", line, re.I)
            if not match:
                continue
            v = quote = match[0]
        if k == "class" and v.startswith("ip"):
            label, v = "Степень защиты", v.upper()
        yield characteristic(
            label,
            v,
            quote,
            origin="profile",
            source=SOURCES[field],
            unit=UNITS.get(k),
            role=k,
            compare=not technical and k != "continuous",
        )


def merge(facts: list, item: dict) -> None:
    """Сводим повтор одной цитаты, сохраняя различающиеся имена, контекст, оси и роли."""
    for other in facts:
        if other["source"] != item["source"] or other["operator"] != item["operator"]:
            continue
        if (
            key(other["original_name"]) != key(item["original_name"])
            or other["scope"] != item["scope"]
        ):
            continue
        if (
            other["role"] == "тип"
            and item["origin"] == "vlm"
            and key(item["value"]).startswith(key(other["value"]) + " ")
            and item["evidence"].startswith(other["evidence"])
            and not item["unit"]
        ):
            # Полный исходный тип сохраняем вместе с фактически проверяемой частью.
            other.update(
                compared_value=other["value"],
                value=item["value"],
                display_value=item["display_value"],
                evidence=item["evidence"],
            )
        if literal(other["display_value"]) != literal(item["display_value"]):
            continue
        if other["evidence"] not in item["evidence"] and item["evidence"] not in other["evidence"]:
            continue
        if (
            other["role"] != item["role"]
            and item["origin"] not in {"vlm", "literal", "rule"}
            and other["origin"] != "field"
        ):
            continue
        if "comparison" in item["usage"]:
            other.update(usage=item["usage"], limitation=item["limitation"])
        if item["origin"] != other["origin"]:
            other.setdefault("origins", [other["origin"]])
            if item["origin"] not in other["origins"]:
                other["origins"].append(item["origin"])
        return
    facts.append(item)


def model_constraint(row: dict, item: dict) -> dict | None:
    """Только однозначные обозначения и типы могут сами становиться строгим словарным условием."""
    if (
        item["resolution"] not in {"canonical", "alias"}
        or item["operator"] != "="
        or item.get("unit_issue")
    ):
        return None
    d = dictionary()
    n, v = item["name"], item["value"]
    role = d.definitions[n].get("role")
    if d.definitions[n].get("custom_role") or (
        (item["resolution"] == "alias" or d.definitions[n]["aliases"]) and not role
    ):
        label, value, unit, issue = d.normalized(n, v, item["unit"] or "", item.get("area", ""))
        typed = dict(name=label, value=value, unit=unit)
        return None if issue else dict(**typed, evidence=item["evidence"], origin="vlm")
    if item["unit"]:
        return None
    if role == "type":
        if not key(row["name"].lstrip(" -–—")).startswith(key(v)) or re.search(r"\d", v):
            return None
    elif role in {"mark", "model", "designation"}:
        if not (re.search(r"\d", v) and re.search("[а-яa-z]", key(v))):
            return None
        if re.match(r"^(?:IP|RAL|DIN|ГОСТ|DN|PN|Д[Уу]|Р[Уу]|М\d|M\d)", v, re.I):
            return None
    else:
        return None
    typed, issue = d.fact(n, v)
    return None if issue else dict(**typed, evidence=item["evidence"], origin="vlm")


def field_facts(row: dict, names: bool) -> list[dict]:
    facts = []
    d = dictionary()
    for field, title in (("article", "Артикул"), ("brand", "Бренд"), ("note", "Примечание")):
        if value := row.get(field):
            if field == "brand" and re.match(r"^(ооо|зао|ао|оао|пао)\b", value, re.I):
                title = d.roles["organization"]
            if field != "note" or names:
                merge(
                    facts,
                    characteristic(
                        title,
                        value,
                        value,
                        origin="field",
                        source=SOURCES[field],
                        compare=field != "note" or bool(PROJECT_RULE.search(value)),
                    ),
                )
    if names and (match := PROJECT_RULE.search(row["name"])):
        facts.append(
            characteristic("Условие подбора", match[0], match[0], origin="rule", compare=True)
        )
    return facts


def parsed_constraints(row: dict, family: str | None, parsed: list) -> list[dict]:
    d = dictionary()
    verified = []
    designations = {q for f, q in parsed if f["name"] == d.roles["designation"]}
    for raw, quote in parsed:
        role = d.definitions[raw["name"]].get("role")
        if role in {"cores", "section", "cable_mark"} and (
            family in {"шкаф", "цоколь шкафа"}
            or role in {"cores", "section"}
            and re.search(r"\d+\s*[×хx]\s*\d+\s*[×хx]\s*\d+", row["name"], re.I)
        ):
            continue
        if role in {"voltage", "current"} and re.search(r"\d\s+[ва]\b", quote):
            continue
        if any(
            f["name"] == raw["name"] and comparable(f) == comparable(raw) and f["evidence"] == quote
            for f in verified
        ):
            continue
        origin = "designation" if quote in designations and role != "designation" else "rule"
        verified.append(dict(**raw, origin=origin, evidence=quote))
    return verified


def model_facts(
    row: dict, proposals: list, family: str | None, verified: list, ordinary: bool
) -> list[dict]:
    d = dictionary()
    model = []
    for item in proposals:
        label = item["original_name"]
        if item["name"] in {
            d.roles["cores"],
            d.roles["section"],
            d.roles["cable_mark"],
        } and family in {"шкаф", "цоколь шкафа"}:
            continue
        prop = characteristic(
            label,
            item["value"],
            item["evidence"],
            unit=item["unit"],
            operator=item["operator"],
            source=item["source"],
            resolved=item,
            origin="vlm",
        )
        if ordinary and (typed := model_constraint(row, item)):
            if not any(f["name"] == typed["name"] for f in verified):
                verified.append(typed)
        model.append(prop)
    return model


def describe_constraints(
    row: dict, facts: list, verified: list, comparison: dict, ordinary: bool
) -> None:
    for f in [*verified, *(v for v in comparison["wanted"] if v not in verified)]:
        quote = f.get("evidence") or f["value"]
        field = source_field(row, quote, f["name"])
        if not field:
            field, quote = "name", row["name"]
        if f.get("origin") == "vlm":
            continue
        prop = characteristic(
            f["name"],
            f["value"],
            quote,
            unit=f.get("unit"),
            source=SOURCES[field],
            origin=f.get("origin", "rule"),
            compare=ordinary and f in comparison["wanted"],
        )
        merge(facts, prop)
    if ordinary:
        for token in comparison["residual"]:
            field = "note" if token in essentials(row.get("note") or "") else "name"
            match = re.search(re.escape(token), row[field], re.I)
            quote = match[0] if match else row[field]
            merge(
                facts,
                characteristic(
                    "Обозначение",
                    token,
                    quote,
                    source=SOURCES[field],
                    origin="designation",
                    compare=True,
                ),
            )


def prepare(row: dict, proposals: list, *, names: bool = True) -> dict:
    """Объединение до запроса к каталогу. Проекции хранятся вместе в контрольной точке."""
    token = _area.set(area_for(row["name"]))
    try:
        return _prepare(row, proposals, names)
    finally:
        _area.reset(token)


def _prepare(row, proposals, names):
    custom = profile(row)
    family = technical_family(row)
    technical = requirements(row, family) if family else []
    facts = [technical_fact(f) for f in technical]
    if (
        names
        and not family
        and re.search(r"рам[аы]\b|стал[ьи]\b|[вшгд]\s*[×хx]\s*[вшгд]", row["name"], re.I)
    ):
        for measure in measurements(row["name"], ""):
            if measure.get("scope") or measure["role"] in {"ось в", "ось ш", "ось г", "ось д"}:
                prop = technical_fact(measure)
                prop.update(usage=["search"], limitation=prop["limitation"] or TEXT_ONLY)
                merge(facts, prop)
    literals = literal_facts(row["name"], allow_article=not row.get("article")) if names else []
    for prop in profile_facts(row, custom, bool(family), literals):
        merge(facts, prop)
    for prop in field_facts(row, names):
        merge(facts, prop)
    parsed = [(f, q) for f, q in parsed_fields(row) if f["name"] != "Артикул"]
    explicit = valve_request(row) or energy_request(row)
    verified = explicit[1] if explicit else parsed_constraints(row, family, parsed)
    ordinary = not (custom or family)
    if ordinary and not explicit and names:
        for fact in title_requirements(row["name"]):
            if not any(
                f["name"] == fact["name"] and comparable(f) == comparable(fact) for f in verified
            ):
                verified.append(fact)
    model = model_facts(row, proposals, family, verified, ordinary and not explicit)
    comparison = comparison_input(row, verified, parsed)
    options = requested(row)
    if names:
        describe_constraints(row, facts, verified, comparison, ordinary)
    else:
        # При выборе одного артикульного канала проверяются исполнение, тип и обозначения.
        must = list(comparison["wanted"]) if ordinary else []
        must.extend(
            dict(**f, evidence=quote)
            for f, quote in options
            if not any(x["name"] == f["name"] for x in must)
        )
        if kind := product_type(row["name"]):
            must.append(dict(name="Тип изделия", value=kind))
        describe_constraints(
            row, facts, must, dict(wanted=must, residual=sorted(essentials(row["name"]))), True
        )
        for f in facts:
            if f["source"] != "Article":
                f["usage"] = ["comparison"]
    if names:
        for item in literals:
            if item["name"] == "Размеры" and any(v["role"].startswith("ось ") for v in facts):
                continue
            merge(
                facts,
                characteristic(
                    item["name"],
                    item["value"],
                    item["evidence"],
                    unit=item["unit"],
                    origin="literal",
                ),
            )
        for prop in model:
            if ordinary and any(
                f["name"] == prop["name"]
                and f.get("evidence") == prop["evidence"]
                and literal(f["value"]) == literal(prop["value"])
                and f.get("unit") == prop["unit"]
                and prop["operator"] == "="
                for f in comparison["wanted"]
            ):
                prop.update(usage=["search", "comparison"], limitation=None)
            merge(facts, prop)
    return dict(
        characteristics=facts,
        article_options=options,
        verified=verified,
        profile=custom,
        family=family,
        requirements=technical,
        comparison=comparison,
    )
