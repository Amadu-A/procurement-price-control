# app/domain/catalog_characteristics.py
"""Наборы характеристик из отдельных наблюдений поставщика."""

import hashlib
import json
from collections import defaultdict

from app.domain.characteristics import dictionary


def raw_parameters(raw: dict):
    """Возвращает исходные тройки. Коммерческие поля сюда не входят."""

    def unpack(entries):
        if isinstance(entries, dict):
            entries = (
                [entries]
                if "name" in entries
                else [
                    {"name": k, **(v if isinstance(v, dict) else {"value": v})}
                    for k, v in entries.items()
                ]
            )
        for entry in entries if isinstance(entries, list) else ():
            if isinstance(entry, dict) and entry.get("name") and entry.get("value") is not None:
                yield str(entry["name"]), str(entry["value"]), str(entry.get("unit") or "")

    yield from unpack(raw.get("param"))
    yield from unpack(raw.get("technicalSpecifications"))
    for key, label in dictionary().data["normalization"]["source_fields"].items():
        if raw.get(key):
            yield label, str(raw[key]), ""
    dimensions = raw.get("weightAndDimensions")
    if isinstance(dimensions, dict):
        for key, value in sorted(dimensions.items()):
            if value is not None:
                yield "Габариты API — " + key, str(value), ""


def triplet(fact):
    return fact["name"], fact["value"], fact["unit"] or ""


def objects(values):
    return [{"name": n, "value": v, "unit": u or None} for n, v, u in sorted(values)]


def compose(observations: list, previous: dict):
    """Выносит пересечение в карточку, сохраняя самостоятельный набор каждого наблюдения."""
    d = dictionary()
    sources, facts, signatures = [], [], []
    for row in observations:
        raw = row["raw"]
        if not raw:
            continue
        parameters = list(raw_parameters(raw))
        if not parameters:
            continue
        digest = hashlib.sha256(json.dumps(parameters, ensure_ascii=False).encode()).hexdigest()
        signatures.append((str(row["offer_id"]), str(row["source_id"]), row["origin"], digest))
        facts.append((row.get("observation_id"), parameters))
    if (
        previous.get("version") == d.version
        and [tuple(x["signature"]) for x in previous["sources"]] == signatures
    ):
        return None
    sets = []
    variants = defaultdict(set)
    for signature, (observation_id, parameters) in zip(signatures, facts, strict=True):
        values, issues = set(), []
        for name, value, unit in parameters:
            canonical, normalized, symbol, issue = d.normalized(name, value, unit)
            triple = canonical, normalized, symbol or ""
            values.add(triple)
            variants[canonical].add(triple[1:])
            if issue:
                issues.append(
                    {
                        "name": name,
                        "value": value,
                        "unit": unit or None,
                        "canonical": canonical,
                        "reason": issue,
                    }
                )
        sets.append(values)
        sources.append({"signature": signature, "observation_id": observation_id, "issues": issues})
    conflicts = sorted(n for n, alternatives in variants.items() if len(alternatives) > 1)
    common = set.intersection(*sets) if sets else set()
    common = {v for v in common if v[0] not in conflicts}
    for src, values in zip(sources, sets, strict=True):
        src["additional"] = objects(values - common)
    return {
        "characteristics": objects(common),
        "characteristic_provenance": {
            "version": d.version,
            "sources": sources,
            "conflicts": conflicts,
        },
    }
