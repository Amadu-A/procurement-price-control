# app/domain/catalog_enrichment.py
"""Проверка текстового источника предложения и объединение с приоритетным прайсом."""

import hashlib
import json
import re
from collections import defaultdict

from app.domain.catalog_characteristics import objects, triplet
from app.domain.catalog_text import belongs_to_item, literal_facts, literal_proposal
from app.domain.characteristics import dictionary, key
from app.domain.specification_evidence import validate_row
from app.domain.specification_grounding import grounded as quoted
from app.domain.terms import area_for

PROMPT_VERSION = 1
VALIDATION_VERSION = 4
FLANGE = {
    "Тип фланца": r"\bтип\s*(\d{2})\b",
    "Ряд фланца": r"\bряд\s*(\d+)\b",
    "Исполнение уплотнительной поверхности": r"\bисп(?:олнение|\.)?\s*([A-Za-zА-Яа-я])\b",
}


def input_hash(fields):
    return hashlib.sha256(
        json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def model_row(index, fields):
    # Категория — контекст. Признак изделия требует фрагмента самого предложения.
    return dict(
        row_id=index,
        name=fields["name"][:1500],
        article=fields["article"] or "",
        brand=fields["brand"] or "",
        note=(fields["description"] or "")[:2500],
        mpn=fields["mpn"],
        manufacturer=fields["manufacturer"],
        category=fields["category"],
        catalog_name=fields["catalog_name"],
        supplied=fields["structured"][:60],
    )


def validate_catalog_row(row, proposals):
    facts, issues = validate_row(row, proposals)
    rules, _ = validate_row(row, [])
    facts.extend(rules)
    for field, role in (("mpn", "mpn"), ("manufacturer", "maker")):
        label = dictionary().roles.get(role)
        if label and row.get(field):
            fact, issue = dictionary().fact(label, row[field])
            if not issue:
                facts.append(dict(**fact, evidence=row[field], origin="rule"))
    if "фланец" in key(row["name"]) or "фланцы" in key(row["name"]):
        for name, pattern in FLANGE.items():
            for found in re.finditer(pattern, row["name"], re.I):
                fact, issue = dictionary().fact(name, found[1])
                if not issue:
                    facts.append(dict(**fact, evidence=found[0], origin="rule"))
    for f in literal_facts(row["name"]):
        if f["name"] == "Материал":
            facts = [
                old
                for old in facts
                if old["name"] != "Материал" or old["evidence"] not in f["evidence"]
            ]
        facts.append(f)
    grounded = {triplet(f): f for f in facts if belongs_to_item(row, f)}
    unresolved = []
    for issue in issues:
        proposal = issue.get("proposal") if isinstance(issue, dict) else None
        if not isinstance(proposal, dict) or issue["category"] not in (
            "unsupported_interpretation",
            "ungrounded",
        ):
            unresolved.append(issue)
            continue
        n, v, u, evidence = (proposal[k] for k in ("name", "value", "unit", "evidence"))
        d = dictionary()
        fact, error = d.fact(n, v, u)
        texts = [
            row.get(k) or "" for k in ("name", "note", "article", "brand", "mpn", "manufacturer")
        ]
        if error or not any(evidence in field for field in texts):
            unresolved.append(issue)
            continue
        k = triplet(fact)
        if k in grounded:
            continue
        literal = literal_proposal(row, proposal, grounded.values())
        if literal:
            grounded[triplet(literal)] = dict(**literal, origin="vlm", evidence=evidence)
            continue
        # Проверка подписанного значения по всему фрагменту, включая единицу измерения.
        labels = [n, *d.definitions[fact["name"]]["aliases"]]
        label = "(?:" + "|".join(re.escape(s) for s in labels) + ")"
        unit = r"\s*" + re.escape(u) if u else ""
        pattern = (
            r"(?<!\w)" + label + r"(?:\s*[:=]\s*|\s+)" + re.escape(v) + unit + r"(?![\w.,]\d|\w)"
        )
        if any(
            any(evidence in m[0] or m[0] in evidence for m in re.finditer(pattern, t, re.I))
            for t in texts
        ):
            grounded[k] = dict(**fact, origin="vlm", evidence=evidence)
        else:
            unresolved.append(issue)
    retained = [tag(f, area_for(row["name"])) for f in grounded.values() if belongs_to_item(row, f)]
    return retained + unclassified(row, unresolved), unresolved


def tag(f, area):
    """Пересмотр имени по сохранённому исходнику, без повторного запроса к модели."""
    name = f.get("original_name") or f["name"]
    d = dictionary()
    unit = f.get("unit")
    result = {k: v for k, v in f.items() if k not in ("unit_issue", "usage", "role", "scope")}
    result.update(d.describe(name, unit, area))
    if (
        result["resolution"] in ("original", "general")
        or result.get("unit_issue")
        or f.get("operator", "=") != "="
    ):
        result["usage"] = ["search"]
    elif f.get("usage") == ["search"]:
        canonical, value, symbol, error = d.normalized(name, f["value"], unit or "", area)
        if error or f.get("search_reason"):
            result["usage"] = ["search"]
        else:
            result.update(name=canonical, value=value, unit=symbol)
    return result


def unclassified(row, issues):
    proposals = [
        i["proposal"]
        for i in issues
        if isinstance(i, dict)
        and i.get("proposal")
        and i.get("category") in {"unsupported_rule", "unsupported_interpretation"}
    ]
    facts, _ = quoted(row, proposals)
    return [
        dict(f, usage=["search"])
        for f in facts
        if (f["resolution"] in ("original", "general") or f.get("unit_issue"))
        and belongs_to_item(row, f)
    ]


def read_answer(content):
    """При обрыве JSON восстанавливает только полностью полученные объекты позиций."""
    try:
        items = json.loads(content)["items"]
        return items if isinstance(items, list) else []
    except (ValueError, TypeError, KeyError):
        pass
    if not isinstance(content, str):
        return []
    match = re.match(r'^\s*\{\s*"items"\s*:\s*\[', content)
    if not match:
        return []
    decoder = json.JSONDecoder()
    tail = content[match.end() :].lstrip()
    result = []
    while tail.startswith("{"):
        try:
            item, end = decoder.raw_decode(tail)
        except ValueError:
            break
        result.append(item)
        tail = tail[end:].lstrip()
        if not tail.startswith(","):
            break
        tail = tail[1:].lstrip()
    return result


def merge_text_sources(base, provenance, extractions):
    """Добавляет только однозначные факты, сохраняя исходные наборы конкретных SKU."""
    meta = dict(provenance)
    meta.pop("text_sources", None)
    meta.pop("text_names", None)
    meta.pop("text_conflicts", None)
    if not extractions:
        return base, meta
    structured = defaultdict(set)
    for f in base:
        structured[f["name"]].add(triplet(f))
    for src in meta["sources"]:
        for f in src.get("additional", []):
            structured[f["name"]].add(triplet(f))
    levels = defaultdict(lambda: defaultdict(set))
    for src in extractions:
        for fact in src["facts"]:
            if fact.get("usage") == ["search"]:
                continue
            levels[fact["name"]][fact["origin"]].add(triplet(fact))
    additions = set()
    disputed = set(meta.get("current_conflicts", []))
    for name, by_origin in levels.items():
        preferred = structured.get(name) or by_origin.get("rule") or by_origin["vlm"]
        all_values = set().union(preferred, *by_origin.values())
        # Регистр обычного названия не меняет тип. Коды, модели и единицы не сворачиваем.
        if (
            name == "Тип изделия"
            and len(all_values) > 1
            and all(
                not unit and re.fullmatch(r"[а-яёА-ЯЁ -]+", value) for _, value, unit in all_values
            )
        ):
            if len({v.casefold() for _, v, _ in all_values}) == 1:
                preferred = all_values = {min(preferred)}
        if len(all_values) > 1:
            disputed.add(name)
        if name not in structured and name not in disputed and len(preferred) == 1:
            additions.update(preferred)
    meta.update(
        text_sources=extractions,
        text_names=sorted(n for n, _, _ in additions),
        text_conflicts=sorted(disputed.intersection(levels)),
    )
    return objects({triplet(f) for f in base} | additions), meta
