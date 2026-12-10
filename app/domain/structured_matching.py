# app/domain/structured_matching.py
"""Подтверждение требований на конкретном предложении до выбора его цены."""

import re
from collections import defaultdict

from app.domain.catalog_characteristics import effective_values, objects, snapshot_values, triplet
from app.domain.characteristics import dictionary, key
from app.domain.specification_characteristic_matching import (
    brand_agrees,
    canonical,
    contains,
    essentials,
)
from app.domain.specification_evidence import cable_designations, comparable, interpreted


def required_designations(row, wanted):
    """Отмечает исходные обозначения, которые уже будут проверены как структурированные факты."""
    residual = essentials(row["name"]) | essentials(row.get("note", ""))
    checked = {(fact["name"], comparable(fact)) for fact in wanted}
    for field in ("name", "note"):
        for fact, fragment in interpreted(row.get(field, ""), row["name"]):
            if (fact["name"], comparable(fact)) in checked:
                residual.difference_update(essentials(fragment))
    return residual


def facts_by_name(facts):
    result = defaultdict(set)
    for fact in facts:
        result[fact["name"]].add(comparable(fact))
    return result


def matches_value(role, fact, options, requirements):
    """Возвращает совпадение, противоречие либо отсутствие подтверждённой интерпретации."""
    v = comparable(fact)
    if not options:
        return None
    if options == {v}:
        return True
    if (
        role == "type"
        and v[0] in {"провод", "кабель"}
        and all(name in requirements for name in ("cable_mark", "cores", "section"))
        and options <= {("провод", ""), ("кабель", "")}
    ):
        return True
    if role == "pitch" and v[0] == "стандартный":
        thread = requirements.get("thread", "")
        expected = (
            dictionary()
            .data["normalization"]["metric_coarse_pitch_mm"]
            .get(thread.removeprefix("м"))
        )
        if expected and options == {(expected, "мм")}:
            return True
    if role == "standard":
        # Список альтернатив даёт основание искать явное подтверждение в названии.
        def norm(s):
            return s.strip().removeprefix("гост ")

        if any(
            "/" in val and norm(v[0]) in {norm(x) for x in val.split("/")} for val, _ in options
        ):
            return None
        if v in options:
            return True
    if role == "cable_mark" and {s for s, _ in options} == {v[0].replace("нг-ls", "нг(а)-ls")}:
        # Отсутствующая категория не подтверждает применимость современного исполнения.
        return None
    return False


def reasons_for_offer(row, wanted, offer, primary, own, shared, residual):
    d = dictionary()
    desc = offer.get("name") or ""
    text = canonical(desc + " " + str(offer.get("mpn") or ""))
    if "изготовление по месту" in key(row.get("note", "")):
        return False, ["Указано изготовление по месту по проекту"]
    if row.get("brand") and not brand_agrees(row["brand"], offer):
        if offer.get("brand") or offer.get("manufacturer"):
            return False, ["Отличается бренд или производитель"]
        return False, ["Не подтверждена организация или торговая марка"]
    title = facts_by_name(f for f, _ in interpreted(desc, desc))
    properties = facts_by_name(own)
    if d.roles["cable_mark"] in {f["name"] for f in wanted}:
        for value, _ in properties.get("Тип", set()):
            if re.match(r"^[ак]?ввг", value, re.I):
                mark = next((m for m, _ in cable_designations(value)), value)
                properties[d.roles["cable_mark"]].add((key(mark), ""))
    reference = facts_by_name(primary)
    missing = ["Нет обозначения " + f for f in sorted(residual) if not contains(text, f)]
    req = {d.definitions[f["name"]].get("role"): key(f["value"]) for f in wanted}
    own_missing, reference_missing = [], []
    for fact in wanted:
        n = fact["name"]
        role = d.definitions[n].get("role")
        local = matches_value(role, fact, properties[n], req)
        named = matches_value(role, fact, title[n], req)
        if role == "standard" and re.search(r"\b(?:аналог\w*|или)\s+(?:дин|din|гост)\b", key(desc)):
            named = None
        if False in (local, named):
            return False, [
                "Противоречие: "
                + n
                + " ("
                + ", ".join(x[0] for x in sorted(properties[n] | title[n]))
                + ")"
            ]
        if named is True:
            continue
        if (
            role == "type"
            and not title[n]
            and text.startswith(canonical(fact["value"]))
            and contains(text, canonical(fact["value"]))
        ):
            continue
        if role in {"brand", "maker", "organization"} and brand_agrees(fact["value"], offer):
            continue
        if role in {"mark", "model", "article", "designation", "series"} and contains(
            text, canonical(fact["value"])
        ):
            continue
        if local is not True:
            own_missing.append("Не подтверждено: " + n + " " + fact["value"])
        if n not in shared or matches_value(role, fact, reference[n], req) is not True:
            reference_missing.append("Не подтверждено: " + n + " " + fact["value"])
    errors = missing + min((own_missing, reference_missing), key=len)
    return not errors, errors


def evaluate(row, features, ranked, cards):
    wanted = features.get("verified", [])
    d = dictionary()
    specific = any(f["name"] != d.roles["type"] for f in wanted)
    typed = any(f["name"] == d.roles["type"] for f in wanted)
    residual = required_designations(row, wanted)
    diagnostic = []
    accepted = []
    for pid, score in ranked:
        card = cards.get(pid)
        report = {
            "product_id": pid,
            "score": score,
            "source": "postgres" if score is None else "qdrant",
            "offers": [],
        }
        diagnostic.append(report)
        if not card:
            report["reason"] = "Карточка недоступна"
            continue
        report["name"] = card["name"]
        refs = defaultdict(list)
        for src in card["provenance"].get("sources", []):
            refs[src["signature"][0]].append(src)
        common = card["common"]
        meta = card["provenance"]
        shared = {
            f["name"]
            for f in common
            if "упаков" not in key(f["name"])
            and "фасовк" not in key(f["name"])
            and f["name"] not in {"Единица измерения", "Длина бухты", "Комплектация", "Длина"}
        }
        shared.difference_update(meta.get("current_conflicts", meta.get("conflicts", [])))
        matches = []
        for offer in card["offer_facts"]:
            primary_group = meta.get("reference_group")
            same_variant = not (
                primary_group
                and offer.get("sku")
                and str(offer.get("supplier_id")) == primary_group[0]
                and str(offer["sku"]) != primary_group[1]
            )
            sources = refs[offer["id"]]
            if sources and (group := sources[0].get("group")):
                sources = [s for s in meta["sources"] if s.get("group") == group]
            own = objects(
                effective_values(
                    [
                        (s.get("observed_at", ""), {triplet(f) for f in snapshot_values(common, s)})
                        for s in sources
                    ]
                )
            )
            ok, missing = (
                reasons_for_offer(
                    row,
                    wanted,
                    offer,
                    common,
                    own,
                    shared if meta.get("authoritative") and same_variant else set(),
                    residual,
                )
                if typed and specific
                else (False, ["Недостаточно исходных признаков"])
            )
            report["offers"].append({"id": offer["id"], "accepted": ok, "reasons": missing})
            if ok:
                matches.append(offer["id"])
        if matches:
            signature = (
                canonical(card.get("brand") or ""),
                canonical(card.get("model") or ""),
                essentials(card["name"]),
            )
            roles = {d.definitions[f["name"]].get("role") for f in wanted}
            if "hose" in roles or {"cable_mark", "cores", "section"} <= roles:
                signature = tuple(sorted((f["name"], comparable(f)) for f in wanted))
            accepted.append((pid, score, matches, signature))
    if not accepted or any(a[3] != accepted[0][3] for a in accepted):
        return None, diagnostic
    accepted.sort(key=lambda a: a[1] if a[1] is not None else -1, reverse=True)
    pid, score, allowed, _ = accepted[0]
    result = [pid, "name", score, allowed]
    if len(accepted) > 1:
        result.append([[other, rank, ids] for other, rank, ids, _ in accepted[1:]])
    return result, diagnostic
