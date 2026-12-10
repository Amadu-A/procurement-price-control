# app/domain/specification_evidence.py
"""Проверяемое извлечение характеристик из исходной строки спецификации."""

import re
from functools import lru_cache

from app.domain.catalog_characteristics import triplet
from app.domain.characteristics import dictionary, key

FIELDS = ("name", "article", "brand", "note")


@lru_cache(maxsize=4096)
def boundary(fragment):
    return re.compile(r"(?<!\w)" + re.escape(fragment) + r"(?!\w)", re.I)


@lru_cache(maxsize=4096)
def interpreted(text: str, context: str):
    """Известные грамматики дают и значение, и конкретное место его происхождения."""
    d = dictionary()
    result = []
    for name, forms in d.values.items():
        if d.definitions[name].get("text_via_rule"):
            continue
        candidates = []
        for alias, canonical in forms.items():
            if match := boundary(alias).search(text.replace("ё", "е").replace("Ё", "Е")):
                candidates.append(
                    (match.start(), -len(match[0]), canonical, text[match.start() : match.end()])
                )
        candidates.sort()
        if name == d.roles["type"]:
            candidates = candidates[:1]
        for _, _, value, fragment in candidates:
            result.append((d.fact(name, value)[0], fragment))
    for name, rule, unit, scope in d.rules:
        if scope and not d.contexts[scope].search(context):
            continue
        for match in rule.finditer(text):
            if name == d.roles["thread"] and (
                text[match.end() :].lstrip().startswith("/")
                or d.unit(key(match[0]))[1] == "volume"
                and re.search(r"\d\s*$", text[: match.start()])
            ):
                # В расходе «15 м3/ч» и объёме «10 м3» единица не обозначает резьбу.
                continue
            fact, error = d.fact(name, match["value"], match.groupdict().get("unit") or unit)
            if not error:
                fragment = match["value"] if name == d.roles["cable_mark"] else match[0]
                result.append((fact, fragment))
    return result


def supported(row, proposal, parsed):
    d = dictionary()
    if not isinstance(proposal, dict) or set(proposal) != {"name", "value", "unit", "evidence"}:
        return None, "Неверная структура характеристики"
    n, v, u, e = (proposal[k] for k in ("name", "value", "unit", "evidence"))
    if (
        not all(isinstance(x, str) and x.strip() for x in (n, v, e))
        or u is not None
        and not isinstance(u, str)
    ):
        return None, "Неверный тип значения"
    if n not in d.definitions:
        return None, "Название отсутствует среди канонических"
    inputs = [row.get(k) or "" for k in FIELDS]
    if not any(e in field for field in inputs):
        return None, "Фрагмент отсутствует в исходной строке"
    fact, issue = d.fact(n, v, u)
    if issue:
        return None, issue

    def same(left, right):
        return (
            key(left["value"]) == key(right["value"])
            and left["unit"] == right["unit"]
            and left["name"] == right["name"]
        )

    for candidate, fragment in parsed:
        if same(fact, candidate) and fragment in e:
            return fact, None
    role = d.definitions[n].get("role")
    if role == "type" and not u and not any(x["name"] == n for x, _ in parsed):
        head = row["name"].lstrip(" -–—").casefold()
        if (
            key(v) == key(e)
            and re.fullmatch(r"[а-яА-ЯёЁa-zA-Z]+(?: [а-яА-ЯёЁa-zA-Z]+){0,2}", v)
            and boundary(v).match(head)
        ):
            return fact, None
    if role in {"article", "brand", "maker"}:
        field = "article" if role == "article" else "brand"
        if row.get(field) and key(v) == key(row[field]) and row[field] in e:
            return fact, None
    if (
        role in {"model", "mark", "designation"}
        and not u
        and re.search(r"[А-Яа-яA-Za-z]", v)
        and re.search(r"\d", v)
    ):
        if boundary(v).search(e) and not any(v in fragment for _, fragment in parsed):
            return fact, None
    for label in [n, *d.definitions[n]["aliases"]]:
        match = re.search(re.escape(label) + r"\s*[:=]\s*(.+)$", e, re.I)
        if match:
            explicit, err = d.fact(n, match[1])
            if not err and same(fact, explicit):
                return fact, None
    return None, "Значение или его назначение не подтверждено фрагментом"


def validate_row(row, proposals):
    parsed = []
    for k in ("name", "note"):
        parsed.extend(interpreted(row.get(k) or "", row["name"]))
    verified = {}
    errors = []
    if not isinstance(proposals, list) or len(proposals) > 80:
        return [], ["Неверный список характеристик"]
    for value in proposals:
        fact, issue = supported(row, value, parsed)
        if issue:
            errors.append({"proposal": value, "reason": issue})
        else:
            verified[triplet(fact)] = dict(**fact, evidence=value["evidence"], origin="vlm")
    # Прямо размеченные размеры и типы сохраняются даже при пропуске моделью.
    for fact, evidence in parsed:
        verified.setdefault(triplet(fact), dict(**fact, evidence=evidence, origin="rule"))
    return list(verified.values()), errors


def comparable(fact):
    return key(fact["value"]), fact["unit"] or ""
