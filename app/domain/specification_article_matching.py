# app/domain/specification_article_matching.py
"""Сначала определяем изделие и исполнение. Наличие тарифа не влияет на идентификацию."""

import re
from collections import defaultdict
from itertools import pairwise

from app.domain.specification_article_codes import article as article
from app.domain.specification_article_codes import (
    caption_code,
    evidence,
    extended_code,
    makers,
    mentions,
    other_execution,
    requested_codes,
    source_article,
    whole,
)
from app.domain.specification_article_codes import possible_codes as possible_codes
from app.domain.specification_characteristic_matching import (
    brand_agrees,
    canonical,
    organization,
    product_type,
)
from app.domain.specification_evidence import interpreted
from app.domain.specification_inputs import characteristic, merge, prepare
from app.domain.specification_profiles import assess_profile, kind_of
from app.domain.specification_technical import assess_technical, family_of
from app.domain.structured_matching import assess, offer_contexts

_LABEL = {"Article": "Артикул (N)", "Caption": "Наименование (C)", "Brand": "Бренд"}
_EXTRA_TYPES = re.compile(
    r"\b(?:затвор|задвижка|фильтр|муфта|отвод|амперметр|датчик|реле|манометр|регулятор|вентиль|фитинг|американка|редуктор|расходомер|двигатель)\b"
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
    if row.get("article") and (extra := extended_code(code, row["name"])):
        conflicts.append(
            f"Другое исполнение. Наименование (C) — {caption_code(row['name'], extra)}"
        )
    if row.get("article") and (catalog_mpn := article(card.get("mpn"))):
        if catalog_mpn != code and whole(catalog_mpn, row["name"]):
            conflicts.append(f"Наименование (C) — {card['mpn']}, запрошен {row['article']}")
    if extra := extended_code(code, title):
        conflicts.append(f"В запросе {code}, в названии поставщика — {extra}")
    elif title != card["name"] and (extra := extended_code(code, card["name"])):
        conflicts.append(f"В запросе {code}, в названии карточки — {extra}")
    mpn = offer.get("mpn") or card.get("mpn")
    if mpn and article(mpn) != code:
        conflicts.append(f"В запросе {code}, MPN предложения {mpn}")
    if card.get("configuration_key") and not check["accepted"]:
        check["source_conflicts"].append("Не подтверждена запрошенная комплектация")
    check.update(confirmed_roles=sorted(roles | {"article"}), id=offer.get("id"))
    return check


def _same_maker(value: str, owner: dict) -> bool:
    # Упоминание чужой марки в описании совместимости не отменяет явный бренд.
    if owner.get("brand") or owner.get("manufacturer"):
        owner = dict(owner, name="")
    return brand_agrees(value, owner)


def _assess_card(row, features, card, code, brands):
    """Общие сведения применяются только в пределах подтверждённого исполнения."""
    contexts = (
        offer_contexts({"common": [], "provenance": {}, **card})
        if card.get("offer_facts")
        else [(card, card.get("common", []), card.get("common", []), set(), ())]
    )
    checks = []
    for offer, common, own, shared, disputed in contexts:
        if not card.get("provenance") and not own:
            own = common
        check = _compare(row, features, card, offer, common, own, shared, disputed, code)
        check["article_evidence"] = (
            "field" if article(offer.get("mpn") or card.get("mpn")) == code else "title"
        )
        check["found_article"] = offer.get("mpn") or offer.get("article") or card.get("mpn") or code
        owner = {
            field: offer.get(field) or card.get(field)
            for field in ("brand", "manufacturer", "name")
        }
        matches = []
        for field, value in brands.items():
            if _same_maker(value, owner):
                matches.append(field)
            elif other := owner["brand"] or owner["manufacturer"]:
                check["maker_conflict"] = True
                check["conflicting_characteristics"].append(
                    f"{_LABEL[field]} — {value}, в каталоге — {other}"
                )
        if len({organization(v) for v in brands.values()}) > 1 and len(matches) < len(brands):
            check["conflicting_characteristics"].append("Расходятся производители в исходных полях")
        check["brand_confirmed"] = bool(matches)
        check["execution"] = {
            k: article(offer.get(k) or card.get(k))
            for k in ("variant", "execution", "configuration", "configuration_key", "kit")
            if offer.get(k) or card.get(k)
        }
        if maker := owner["brand"] or owner["manufacturer"]:
            check["execution"]["Производитель"] = organization(maker)
        if mpn := offer.get("mpn") or card.get("mpn"):
            check["execution"]["MPN"] = article(mpn)
        for f in _properties(own):
            if f["name"] in {
                "Условный проход",
                "Номинальное давление",
                "Напряжение питания",
                "Тип крана",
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


def _same_product(compatible, cards):
    """Допускаем сокращённую подпись того же артикула, но не два разных описания."""
    signatures = set()
    descriptions = []
    for pid in compatible:
        card = cards[pid]
        maker = organization(card.get("brand") or card.get("manufacturer") or "")
        mpn = article(card.get("mpn"))
        if not maker or not mpn:
            return False
        signatures.add((maker, mpn))
        title = canonical(article(card["name"]).replace(mpn, ""))
        descriptions.append(set(title.split()) - set(maker.split()))
    # У всех пар должно быть общее описание. Краткое название третьего
    # продавца не доказывает тождество двух разных исполнений.
    descriptions.sort(key=len)
    return (
        len(signatures) == 1
        and bool(descriptions[0])
        and all(a <= b for a, b in pairwise(descriptions))
    )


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
            if name in {"Производитель", "MPN", "Исполнение", "Условный проход"}:
                continue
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
            + ", ".join(f"{k} ({', '.join(sorted(v))})" for k, v in variants.items() if len(v) > 1),
        )
    if len(compatible) > 1 and not _same_product(compatible, cards):
        return [], "ambiguous", "Несколько изделий с одним кодом. Требуется выбрать исполнение"
    branded = any(o["brand_confirmed"] for o in checks)
    if not branded and any(o.get("maker_conflict") for o in excluded):
        return [], "ambiguous", "Не подтверждён производитель, различающий изделия с одним кодом"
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
    if record["code"].isdecimal() and record["suppliers"] and "products.model" not in sources:
        return False
    if any(_same_maker(b, card) for b in brands.values()):
        return True
    return not record["code"].isdecimal() and (
        "products.model" in sources or bool(record["suppliers"])
    )


def _code_labels(row, codes):
    return [
        dict(
            source=field,
            code=code,
            value=row["article"] if field == "Article" else caption_code(row["name"], code),
        )
        for field, values in codes.items()
        for code in sorted(values)
    ]


def _explain(decision, row, codes, kind, reason, **details):
    labels = _code_labels(row, codes)
    parts = [f"{_LABEL[q['source']]} — {q['value']}" for q in labels]
    brands = decision.get("manufacturers", {})
    if kind == "conflict" and len({organization(v) for v in brands.values()}) > 1:
        parts.extend(f"{_LABEL[k]} — {v}" for k, v in brands.items())
    decision.update(kind=kind, reason=reason, codes=labels, **details)
    if parts:
        decision["summary"] = " · ".join([", ".join(parts), reason, *details.get("warnings", ())])


def _caption_hits(row, codes, hits, cards):
    found = mentions(row["name"], codes)
    # «Кран для манометра Acme …» описывает назначение самого крана.
    # Возвращаем код после оборота с «для» лишь при независимом подтверждении
    # типа и марки. Прямое «для Acme …» остаётся ссылкой на совместимость.
    if not codes - found or not (kind := _kind(row["name"])):
        return found
    for code in codes - found:
        prefix, sep, _ = row["name"].rpartition(caption_code(row["name"], code))
        if not sep or re.search(r"\b(?:аналог|совместим\w*|кроме|подходит|взамен)\b", prefix, re.I):
            continue
        for pid in hits[code]:
            card = cards.get(pid)
            if not card or _kind(card["name"]) != kind:
                continue
            maker = article(card.get("brand") or card.get("manufacturer"))
            if maker and re.search(
                r"\bдля\s+\w[^.;:]*\s+" + re.escape(maker) + r"$", article(prefix)
            ):
                found.add(code)
                break
    return found


def decide(
    row: dict, hits: dict, cards: dict, features: dict, keys: dict | None = None
) -> list | None:
    """Сохраняет происхождение и проверку каждого кандидата в общей диагностике строки."""
    keys = keys or requested_codes(row)
    found = {
        "Article": keys["Article"] & hits.keys(),
        "Caption": _caption_hits(row, keys["Caption"] & hits.keys(), hits, cards)
        if keys["Caption"]
        else set(),
    }
    records = []
    for field, codes in found.items():
        for code in sorted(codes):
            for pid in sorted(hits[code]):
                if pid in cards:
                    records.append(dict(evidence(code, cards[pid]), product_id=pid, source=field))
    decision = features["article_decision"] = dict(matches=records)
    if not records and source_article(row.get("article")) and not keys["Article"]:
        _explain(
            decision,
            row,
            {"Article": {article(row["article"])}},
            "invalid",
            "Значение похоже на размер, стандарт или некорректный артикул",
        )
        return None
    if not records:
        # В диагностике пропуска показываем обозначения, а не все поисковые комбинации слов.
        compact = {
            k
            for k in keys["Caption"]
            if " " not in k and re.fullmatch(r"[a-zа-яё]+[-./][\w./+-]+", k)
        }
        _explain(
            decision,
            row,
            {"Article": keys["Article"], "Caption": compact},
            "miss",
            "Полный артикул не найден",
        )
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
    scoped = [(r, seller) for r in records for seller in r["suppliers"] if seller.get("sku_owner")]
    # Предложение по внутреннему коду можно проверить, но нельзя выбирать как MPN.
    # Чужая серия с тем же номером не должна получить приоритет по одному номеру.
    scoped_only = {}
    for r, seller in scoped:
        code = r["code"]
        named = whole(article(seller["sku_owner"]), row["name"])
        if named or not by_code:
            scoped_only[seller["offer_id"]] = (code, r["product_id"], seller["sku_owner"])
    if scoped_only:
        by_code.clear()
        for code, pid, _ in scoped_only.values():
            by_code[code].add(pid)
    if not by_code:
        _explain(
            decision,
            row,
            found,
            "supplier_only",
            "Код поставщика или фрагмент модели не подтверждает MPN",
        )
        return None
    facts = features["characteristics"]
    if brand := brands.get("Caption"):
        merge(facts, characteristic("Бренд", brand, brand, origin="rule", compare=True))
    for code in sorted(found["Caption"] & by_code.keys()):
        raw = caption_code(row["name"], code)
        merge(facts, characteristic("Артикул", raw, raw, origin="rule", compare=True))
    codes = {field: values & by_code.keys() for field, values in found.items()}
    # При пустой N проверяем и отсутствующее в каталоге исполнение из C.
    mismatch = False
    if len(by_code) == 1:
        code = next(iter(by_code))
        for field, values in keys.items():
            alternatives = {k for k in values if other_execution(code, k)}
            if field == "Caption":
                alternatives = mentions(row["name"], alternatives)
            if alternatives:
                codes[field].update(alternatives)
                mismatch = True
    groups = {}
    for code, ids in by_code.items():
        for pid in sorted(ids):
            if pid not in groups:
                groups[pid] = _assess_card(row, features, cards[pid], code, brands)
    if scoped_only:
        names = ", ".join(sorted({name for _, _, name in scoped_only.values()}))
        chosen, kind, reason = (
            [],
            "insufficient",
            f"Код заказа поставщика {names}. MPN не подтверждён",
        )
        for pid, checks in groups.items():
            groups[pid] = [o for o in checks if o.get("id") in scoped_only]
            for o in groups[pid]:
                o["article_evidence"] = "supplier_sku"
    elif mismatch:
        chosen, kind, reason = [], "conflict", "Указаны разные исполнения артикула"
    elif len(by_code) > 1:
        # Даже одна карточка может содержать разные MPN в предложениях продавцов.
        chosen, kind, reason = (
            [],
            "conflict",
            "Разные коды указывают на разные изделия или исполнения",
        )
    else:
        chosen, kind, reason = _choose(groups, cards)
    warnings = sorted(
        {w for pid in chosen for check in groups[pid] for w in check.get("supplier_warnings", ())}
    )
    _explain(decision, row, codes, kind, reason, product_ids=chosen, warnings=warnings)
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
