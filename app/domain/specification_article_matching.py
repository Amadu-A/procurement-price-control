# app/domain/specification_article_matching.py
"""Сначала определяем изделие и исполнение. Наличие тарифа не влияет на идентификацию."""

import re
from collections import defaultdict

from app.domain.specification_article_codes import article as article
from app.domain.specification_article_codes import (
    caption_code,
    evidence,
    extended_code,
    makers,
    mentions,
    requested_codes,
    whole,
)
from app.domain.specification_article_codes import possible_codes as possible_codes
from app.domain.specification_characteristic_matching import (
    brand_agrees,
    canonical,
    product_type,
)
from app.domain.specification_evidence import interpreted
from app.domain.specification_inputs import characteristic, merge, prepare
from app.domain.specification_profiles import assess_profile, kind_of
from app.domain.specification_technical import assess_technical, family_of
from app.domain.structured_matching import assess, offer_contexts

_LABEL = {"Article": "Артикул (N)", "Caption": "Наименование (C)", "Brand": "Бренд"}
_EXTRA_TYPES = re.compile(
    r"\b(?:затвор|задвижка|фильтр|муфта|отвод|амперметр|датчик|реле|манометр|регулятор|вентиль|фитинг|редуктор|расходомер|двигатель)\b"
)


def _kind(title: str) -> str:
    text = canonical(title)
    head = re.split(r"\s+(?:для|под)\s+", text)[0]
    kind = kind_of(text) or family_of(title) or product_type(head)
    if kind:
        return kind if kind not in {"сборка", "аксессуар"} else ""
    return m[0] if (m := _EXTRA_TYPES.search(head)) else ""


def _properties(facts: list[dict]) -> list[dict]:
    """DN и PN не являются внешним диаметром и предельным рабочим давлением."""
    result = []
    for f in facts:
        key = canonical(f["name"])
        if key in {
            "условный диаметр dn",
            "условный диаметр",
            "номинальный диаметр",
            "dn",
            "ду",
            "диаметр условный",
        }:
            f = dict(f, name="Условный проход", unit=None)
        elif key in {"pn", "ру", "номинальное давление pn"}:
            f = dict(f, name="Номинальное давление")
        elif key == "тип крана" and canonical(f["value"]) in {"прямой", "угловой", "проходной"}:
            # Геометрия корпуса не опровергает тип затвора «шаровой».
            continue
        result.append(f)
    return result


def _compare(row, features, card, offer, common, own, shared, disputed, code):
    title = offer.get("name") or card["name"]
    offer = dict(offer, name=title)
    if not card.get("provenance") and not own:
        own = common
    facts = _properties(own)
    if card["name"] != title:
        # Краткое наименование продавца не должно скрывать явно указанный в карточке Ду.
        facts.extend(
            f
            for f, _ in interpreted(card["name"], card["name"])
            if f["name"] in {"Условный проход", "Номинальное давление"}
            and f["name"] not in disputed
            and not any(p["name"] == f["name"] for p in facts)
        )
    if features.get("family"):
        check = assess_technical(row, features["family"], features["requirements"], offer, facts)
    elif features.get("profile"):
        wanted = features["profile"]
        if article(wanted.get("model")) == code and whole(code, title):
            wanted = {k: v for k, v in wanted.items() if k != "model"}
        check = assess_profile(row, wanted, offer, facts)
    else:
        criteria = features["comparison"]
        wanted = [
            f
            for f in criteria["wanted"]
            if f["name"] not in {"Бренд", "Производитель", "Артикул"}
            and not (
                f["name"] in {"Модель", "Обозначение", "Техническое обозначение", "Марка"}
                and article(f["value"]) == code
            )
        ]
        primary = _properties(common)
        check = assess(
            row,
            wanted,
            offer,
            primary,
            facts,
            {f["name"] for f in _properties([p for p in common if p["name"] in shared])},
            set(),
            criteria["kind"],
            criteria["material"],
            disputed,
            article_match=True,
            source_problem=criteria["problem"]
            if (criteria["problem"] or "").startswith("Противоречие")
            else None,
        )
    roles = set(check["confirmed_roles"])
    conflicts = check["conflicting_characteristics"]
    request = _kind(row["name"])
    actual = _kind(title) or _kind(card["name"])
    if request and actual:
        if request == actual:
            roles.add("type")
        elif "type" not in roles:
            conflicts.append(f"Тип в C — {request}, в каталоге — {actual}")
    if extended := extended_code(code, row["name"]):
        conflicts.append(f"В C — {extended}, найден только {code}")
    if offer.get("mpn") and article(offer["mpn"]) != code:
        conflicts.append(f"В запросе {code}, MPN предложения {offer['mpn']}")
    if card.get("configuration_key") and not check["accepted"]:
        check["source_conflicts"].append("Не подтверждена запрошенная комплектация")
    check.update(confirmed_roles=sorted(roles | {"article"}), id=offer.get("id"))
    return check


def _assess_card(row, features, card, code, brands):
    """Общие сведения применяются только в пределах подтверждённого исполнения."""
    contexts = (
        offer_contexts({"common": [], "provenance": {}, **card})
        if card.get("offer_facts")
        else [(card, card.get("common", []), card.get("common", []), set(), ())]
    )
    checks = []
    for offer, common, own, shared, disputed in contexts:
        check = _compare(row, features, card, offer, common, own, shared, disputed, code)
        check["article_evidence"] = (
            "field" if article(offer.get("mpn") or card.get("mpn")) == code else "title"
        )
        owner = {
            field: offer.get(field) or card.get(field)
            for field in ("brand", "manufacturer", "name")
        }
        matches = []
        for field, value in brands.items():
            if brand_agrees(value, owner):
                matches.append(field)
            elif other := owner["brand"] or owner["manufacturer"]:
                check["conflicting_characteristics"].append(
                    f"{_LABEL[field]} — {value}, в каталоге — {other}"
                )
        check["brand_confirmed"] = bool(matches)
        check["execution"] = {
            k: article(offer.get(k) or card.get(k))
            for k in ("variant", "execution", "configuration", "configuration_key", "kit")
            if offer.get(k) or card.get(k)
        }
        for f in _properties(own):
            if f["name"] in {
                "Условный проход",
                "Номинальное давление",
                "Напряжение питания",
                "Исполнение",
            }:
                check["execution"][f["name"]] = canonical(f["value"])
        check["explicit_execution"] = []
        for key, value in re.findall(r"\b(dn|pn)(\d+)\b", canonical(offer.get("name") or "")):
            name = "Условный проход" if key == "dn" else "Номинальное давление"
            check["explicit_execution"].append(name)
            check["execution"][name] = value
        checks.append(check)
    return checks


def _viable(check):
    return not (check["conflicting_characteristics"] or check["source_conflicts"])


def _choose(groups, cards):
    """Пробел в карточке не подтверждает параметр, различающий два исполнения."""
    compatible = {}
    excluded = []
    for pid, checks in groups.items():
        viable = [o for o in checks if _viable(o)]
        excluded.extend(o for o in checks if not _viable(o))
        if viable:
            compatible[pid] = viable
    if not compatible:
        first = excluded[0]
        return [], "conflict", (first["conflicting_characteristics"] + first["source_conflicts"])[0]
    checks = [check for values in compatible.values() for check in values]
    variants = defaultdict(set)
    for check in checks:
        for key, value in check["execution"].items():
            variants[key].add(value)
    # В одной карточке поставщики могут расходиться в описании свойства,
    # не заданного покупателем. Это повод проверить заказ, а не второй MPN.
    if len(compatible) == 1:
        card = cards[next(iter(compatible))]
        meta = card.get("provenance") or {}
        for name in meta.get("current_conflicts", meta.get("conflicts", ())):
            values = variants.get(name, set())
            if len(values) > 1 and not any(name in check["explicit_execution"] for check in checks):
                warning = f"Расхождение поставщиков — {name} ({', '.join(sorted(values))}). До заказа требуется согласование"
                for check in checks:
                    check.setdefault("supplier_warnings", []).append(warning)
                del variants[name]
    if any(len(values) > 1 for values in variants.values()):
        return (
            [],
            "ambiguous",
            "Несколько исполнений. Уточните "
            + ", ".join(k for k, v in variants.items() if len(v) > 1),
        )
    if len(compatible) > 1:
        signatures = {
            (
                article(card.get("brand") or card.get("manufacturer")),
                article(card.get("mpn")),
                canonical(card["name"]),
            )
            for pid in compatible
            for card in [cards[pid]]
        }
        if len(signatures) != 1 or not all(next(iter(signatures))):
            return [], "ambiguous", "Несколько изделий с одним кодом. Требуется выбрать исполнение"
    branded = any(o["brand_confirmed"] for o in checks)
    if not branded and not any("type" in o["confirmed_roles"] for o in checks):
        return (
            [],
            "insufficient",
            "Без подтверждения производителя требуется совпадение типа изделия",
        )
    if excluded:
        # Не приписываем оставшемуся предложению Ду из другого исполнения.
        contradicted = [s for o in excluded for s in o["conflicting_characteristics"]]
        for o in checks:
            if any(m["name"] in s for s in contradicted for m in o["unconfirmed_characteristics"]):
                o["source_conflicts"].append("Не подтверждён параметр, различающий исполнения")
        if not any(_viable(o) for o in checks):
            return [], "ambiguous", "Нет подтверждения различающего параметра исполнения"
    return (
        list(compatible),
        "brand_mpn" if branded else "unique_mpn_type",
        (
            "Совпали производитель и полное обозначение"
            if branded
            else "Полное обозначение уникально, тип изделия совпал"
        ),
    )


def _identifies(record, card, brands):
    sources = record["sources"]
    if not sources:
        return False
    if "products.name" not in sources:
        return True
    # Код в заголовке без поля MPN не превращает номенклатуру другой марки
    # в точное изделие. Числовые ключи особенно часто пересекаются у продавцов.
    if any(brand_agrees(b, card) for b in brands.values()):
        return True
    return not record["code"].isdecimal() and (
        "products.model" in sources or bool(record["suppliers"])
    )


def decide(
    row: dict, hits: dict, cards: dict, features: dict, keys: dict | None = None
) -> list | None:
    """Сохраняет происхождение и проверку каждого кандидата в общей диагностике строки."""
    keys = keys or requested_codes(row)
    found = {
        "Article": keys["Article"] & hits.keys(),
        "Caption": mentions(row["name"], keys["Caption"] & hits.keys()),
    }
    records = []
    for field, codes in found.items():
        for code in sorted(codes):
            for pid in sorted(hits[code]):
                if pid in cards:
                    records.append(dict(evidence(code, cards[pid]), product_id=pid, source=field))
    decision = features["article_decision"] = dict(
        matches=records, kind="miss", reason="Полный артикул не найден"
    )
    if not records:
        return None
    brands = makers(
        row, features, [cards[r["product_id"]] for r in records], set.union(*found.values())
    )
    decision["manufacturers"] = brands
    by_code = defaultdict(set)
    for r in records:
        pid, code = r["product_id"], r["code"]
        card = cards[pid]
        if not _identifies(r, card, brands) and not (
            r["extended"] and any(brand_agrees(b, card) for b in brands.values())
        ):
            continue
        by_code[code].add(pid)
    if not by_code:
        decision.update(
            kind="supplier_only", reason="Код поставщика или фрагмент модели не подтверждает MPN"
        )
        return None
    facts = features["characteristics"]
    if brand := brands.get("Caption"):
        merge(facts, characteristic("Бренд", brand, brand, origin="rule", compare=True))
    for code in sorted(found["Caption"] & by_code.keys()):
        raw = caption_code(row["name"], code)
        merge(facts, characteristic("Артикул", raw, raw, origin="rule", compare=True))
    decision["codes"] = [
        dict(
            source=field,
            code=code,
            value=row["article"] if field == "Article" else caption_code(row["name"], code),
        )
        for field, v in found.items()
        for code in sorted(v & by_code.keys())
    ]
    labels = ", ".join(f"{_LABEL[q['source']]} — {q['value']}" for q in decision["codes"])
    shared_ids = set.intersection(*by_code.values())
    groups = {}
    for code, ids in by_code.items():
        for pid in sorted(ids):
            if pid not in groups:
                groups[pid] = _assess_card(row, features, cards[pid], code, brands)
            extra = next(
                (
                    x["extended"]
                    for x in records
                    if x["product_id"] == pid and x["code"] == code and x["extended"]
                ),
                None,
            )
            if extra:
                for o in groups[pid]:
                    o["conflicting_characteristics"].append(
                        f"В запросе {code}, в названии поставщика — {extra}"
                    )
    if len(by_code) > 1 and not shared_ids:
        chosen, kind, reason = [], "conflict", "Разные коды указывают на разные изделия"
    else:
        chosen, kind, reason = _choose(
            {pid: groups[pid] for pid in groups if pid in shared_ids}, cards
        )
    if kind == "conflict" and len(set(brands.values())) > 1 and "в каталоге" in reason:
        labels += ", " + ", ".join(f"{_LABEL[k]} — {v}" for k, v in brands.items())
    warnings = sorted(
        {w for pid in chosen for check in groups[pid] for w in check.get("supplier_warnings", ())}
    )
    decision.update(
        kind=kind,
        reason=reason,
        summary=" · ".join([labels, reason, *warnings]),
        product_ids=chosen,
        warnings=warnings,
    )
    report = features["candidates"] = []
    accepted = {}
    for pid, checks in groups.items():
        options = []
        for o in checks:
            ok = (
                pid in chosen
                and _viable(o)
                and (o["brand_confirmed"] or "type" in o["confirmed_roles"])
            )
            unknown = o["unconfirmed_characteristics"]
            conflicts = o["conflicting_characteristics"] + o["source_conflicts"]
            notes = [
                f"Неизвестно — {m['name']} {m.get('required_value') or ''}".strip() for m in unknown
            ]
            reasons = (
                notes + warnings
                if ok
                else list(
                    dict.fromkeys(
                        [
                            *conflicts,
                            decision["summary"]
                            if not chosen
                            else "Другое или неподтверждённое исполнение",
                            *notes,
                        ]
                    )
                )
            )
            preliminary = (
                ok
                and not o["brand_confirmed"]
                and bool(unknown)
                and bool(features.get("article_options"))
            )
            o.update(
                accepted=ok,
                match_status="preliminary"
                if preliminary
                else "exact"
                if ok
                else "conflict"
                if conflicts or kind == "conflict"
                else "insufficient",
                pricing_eligibility="automatic" if ok else "excluded",
                relation="same" if ok else "analogue",
                requires_confirmation=not ok or bool(unknown or warnings),
                order_allowed=ok and not unknown and not warnings,
                reasons=reasons,
                differences=[] if ok else reasons,
                technical_comment=". ".join(reasons),
            )
            if ok:
                o["source_conflicts"].extend(warnings)
            if o["id"]:
                options.append(o)
                if ok:
                    accepted[o["id"]] = o
        report.append(
            dict(
                product_id=pid,
                name=cards[pid]["name"],
                source="postgres",
                score=None,
                offers=options,
            )
        )
    if not chosen:
        return None
    pid = chosen[0]
    method = "article" if found["Article"] & by_code.keys() else "article_in_name"

    def selected(ident):
        return [o["id"] for o in groups[ident] if o.get("accepted") and o["id"]]

    return [
        pid,
        method,
        None,
        selected(pid),
        [[extra, None, selected(extra)] for extra in chosen[1:]],
        accepted,
    ]


def exact_match(row: dict, hits: dict, cards: dict, features: dict | None = None) -> str | None:
    request = {"note": "", "unit": "", "article": "", "brand": "", **row}
    match = decide(request, hits, cards, features if features is not None else prepare(request, []))
    return match[0] if match else None
