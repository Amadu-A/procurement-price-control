# app/domain/catalog_characteristics.py
"""Наборы характеристик из отдельных наблюдений поставщика."""

import hashlib
import json
from collections import Counter, defaultdict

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
    if raw.get("unit"):
        yield "unit", str(raw["unit"]), ""
    dimensions = raw.get("weightAndDimensions")
    if isinstance(dimensions, dict):
        for key, value in sorted(dimensions.items()):
            label = dictionary().data["normalization"]["api_fields"].get(key)
            if value is not None and label:
                yield label[0], str(value), label[1]
            elif value is not None:
                yield key, str(value), ""


def triplet(fact):
    return fact["name"], fact["value"], fact["unit"] or ""


def objects(values):
    return [{"name": n, "value": v, "unit": u or None} for n, v, u in sorted(values)]


def snapshot_values(primary, source):
    """Факты одного наблюдения с восстановлением компактно сохранённых общих значений."""
    omitted = set(source.get("excluded", []))
    return [f for f in primary if f["name"] not in omitted] + source.get("additional", [])


def effective_values(snapshots):
    """Для одного SKU берёт поле из новейшего наблюдения, где поставщик его указал."""
    result = {}
    dates = {}
    for observed_at, values in snapshots:
        by_name = defaultdict(set)
        for n, v, u in values:
            by_name[n].add((n, v, u))
        for n, alternatives in by_name.items():
            if n not in result:
                result[n] = alternatives
                dates[n] = observed_at
            elif dates[n] == observed_at:
                result[n].update(alternatives)
    return set().union(*result.values()) if result else set()


def compose(observations: list, previous: dict):
    """Хранит эталон одного SKU и восстанавливаемые исходные наборы всех наблюдений."""
    d = dictionary()
    ordered = sorted(
        observations,
        key=lambda r: (
            str(r.get("observed_at") or ""),
            r.get("observation_id") or 0,
            str(r["offer_id"]),
            r["origin"],
        ),
        reverse=True,
    )
    records = []
    seen = set()
    for row in ordered:
        params = list(raw_parameters(row["raw"])) if row["raw"] else []
        if not params:
            continue
        digest = hashlib.sha256(json.dumps(params, ensure_ascii=False).encode()).hexdigest()
        signature = (str(row["offer_id"]), str(row["source_id"]), row["origin"], digest)
        if signature not in seen:
            group = (
                str(row.get("supplier_id") or row["source_id"]),
                str(row.get("sku") or row["offer_id"]),
            )
            records.append((signature, row, params, group, bool(row.get("reference"))))
            seen.add(signature)
    if previous.get("version") == d.version and [
        (tuple(s["signature"]), tuple(s.get("group", ())), s.get("reference"))
        for s in previous["sources"]
    ] == [(signature, group, reference) for signature, _, _, group, reference in records]:
        return None
    sources, snapshots, groups = [], [], defaultdict(list)
    versions = defaultdict(set)
    preferred = None
    best = None
    for signature, row, params, group, reference in records:
        values, issues = set(), []
        for name, value, unit in params:
            n, v, u, issue = d.normalized(name, value, unit)
            if issue:
                issues.append(
                    dict(name=name, value=value, unit=unit or None, canonical=n, reason=issue)
                )
                continue
            values.add((n, v, u or ""))
            versions[n].add((v, u or ""))
        groups[group].append((str(row.get("observed_at") or ""), values))
        rank = (
            reference,
            str(row.get("observed_at") or ""),
            row.get("observation_id") or 0,
        )
        if values and (best is None or rank > best):
            preferred, best = group, rank
        sources.append(
            dict(
                signature=signature,
                observation_id=row.get("observation_id"),
                observed_at=str(row.get("observed_at") or ""),
                group=list(group),
                reference=reference,
                issues=issues,
            )
        )
        snapshots.append(values)
    primary = effective_values(groups[preferred]) if preferred is not None else set()
    counts = Counter(t[0] for t in primary)
    primary = {t for t in primary if counts[t[0]] == 1}
    for src, values in zip(sources, snapshots, strict=True):
        src["additional"] = objects(values - primary)
        src["excluded"] = sorted({t[0] for t in primary - values})
    current = defaultdict(set)
    for group in groups.values():
        for n, v, u in effective_values(group):
            current[n].add((v, u))
    return {
        "characteristics": objects(primary),
        "characteristic_provenance": {
            "version": d.version,
            "sources": sources,
            "reference_group": list(preferred) if preferred is not None else None,
            "authoritative": bool(best and best[0]),
            "conflicts": sorted(n for n, values in versions.items() if len(values) > 1),
            "current_conflicts": sorted(n for n, values in current.items() if len(values) > 1),
        },
    }
