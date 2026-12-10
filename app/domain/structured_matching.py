# app/domain/structured_matching.py
"""Подтверждение требований на конкретном предложении до выбора его цены."""

from collections import defaultdict

from app.domain.characteristics import dictionary
from app.domain.specification_characteristic_matching import (
    brand_agrees,
    canonical,
    contains,
    essentials,
)
from app.domain.specification_evidence import comparable, interpreted


def required_designations(row, wanted):
    """Отмечает исходные обозначения, которые уже будут проверены как структурированные факты."""
    source = row["name"] + " " + row.get("note", "")
    residual = essentials(source)
    checked = {(fact["name"], comparable(fact)) for fact in wanted}
    for field in ("name", "note"):
        for fact, fragment in interpreted(row.get(field, ""), row["name"]):
            if (fact["name"], comparable(fact)) in checked:
                residual.difference_update(essentials(fragment))
    return residual


def reasons_for_offer(row, wanted, offer, common, snapshots, residual):
    d = dictionary()
    desc = offer.get("name") or ""
    text = canonical(desc + " " + str(offer.get("mpn") or ""))
    if not brand_agrees(row.get("brand", ""), offer):
        return False, ["Отличается бренд или производитель"]
    text_facts = defaultdict(set)
    for fact, _ in interpreted(desc, desc):
        text_facts[fact["name"]].add(comparable(fact))
    missing_fragments = [f for f in sorted(residual) if not contains(text, f)]
    errors = ["Нет обозначения " + f for f in missing_fragments]
    if errors:
        return False, errors
    # Явное противоречие в любом наблюдении этого предложения запрещает выбор.
    coherent = []
    for snap in snapshots or [{}]:
        props = defaultdict(set)
        ignored = {x["canonical"] for x in snap.get("issues", [])}
        for f in common + snap.get("additional", []) if snap else []:
            if f["name"] not in ignored:
                props[f["name"]].add(comparable(f))
        incomplete = []
        for fact in wanted:
            n = fact["name"]
            v = comparable(fact)
            if props[n] and props[n] != {v}:
                return False, [
                    "Противоречие: " + n + " (" + ", ".join(x[0] for x in sorted(props[n])) + ")"
                ]
            if text_facts[n] and text_facts[n] != {v}:
                return False, ["Противоречие в наименовании: " + n]
            if v in props[n] or v in text_facts[n]:
                continue
            role = d.definitions[n].get("role")
            if (
                role == "type"
                and not text_facts[n]
                and contains(text, canonical(fact["value"]))
                and text.startswith(canonical(fact["value"]))
            ):
                continue
            if role in {"brand", "maker"} and brand_agrees(fact["value"], offer):
                continue
            if role in {"designation", "model", "mark", "article"} and contains(
                text, canonical(fact["value"])
            ):
                continue
            incomplete.append("Не подтверждено: " + n + " " + fact["value"])
        coherent.append(incomplete)
    return any(not errs for errs in coherent), min(coherent, key=len)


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
        report = {"product_id": pid, "score": score, "offers": []}
        diagnostic.append(report)
        if not card:
            report["reason"] = "Карточка недоступна"
            continue
        report["name"] = card["name"]
        refs = defaultdict(list)
        for src in card["provenance"].get("sources", []):
            refs[src["signature"][0]].append(src)
        matches = []
        for offer in card["offer_facts"]:
            ok, missing = (
                reasons_for_offer(row, wanted, offer, card["common"], refs[offer["id"]], residual)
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
            accepted.append((pid, score, matches, signature))
    if not accepted or any(a[3] != accepted[0][3] for a in accepted):
        return None, diagnostic
    pid, score, allowed, _ = max(accepted, key=lambda a: a[1])
    return [pid, "name", score, allowed], diagnostic
