# app/infrastructure/database/matching_audit/replay.py
"""Локальное воспроизведение планировщика на исходных строках без подключения к БД."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from itertools import combinations
from uuid import NAMESPACE_URL, UUID, uuid5

from app.domain.product_identity import Evidence, conflict, decision
from app.infrastructure.database.matching_audit.proof import classify
from app.infrastructure.database.product_identity import Item, Plan, make_plan

_SAME = {"price_only", "commercial", "same"}
_CONFLICT = {"mixed", "conflict"}


def components(rows: Iterable[dict], groups: Iterable[Iterable[str]]) -> Iterator[list[dict]]:
    """Замыкание по UUID карточки и рёбрам отбора. Вызывающий загружает карточки целиком."""
    data = {str(r["id"]): r for r in rows}
    parent = {key: key for key in data}

    def root(key: str) -> str:
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    cards = {}
    for key, row in data.items():
        parent[key] = cards.setdefault(str(row["product_id"]), key)
    for group in groups:
        anchor = None
        for key in group:
            member = root(str(key))
            if anchor is None:
                anchor = member
            else:
                parent[member] = anchor
    result = defaultdict(list)
    for key in sorted(data):
        result[root(key)].append(data[key])
    yield from (part for part in result.values() if len(part) > 1)


def _uuid(value) -> UUID:
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except ValueError:
        # Читаемые идентификаторы синтетических предложений.
        return uuid5(NAMESPACE_URL, str(value))


def _key(row: dict) -> tuple:
    return _uuid(row["source_id"]), str(row["source_item_key"])


def _plan(previous: list[dict], batch: list[dict]) -> tuple[Plan, list[dict]]:
    """Вся переданная компонента уже отобрана. Без SQL и без подмешивания полей карточки."""
    entries, cards, data, previous_ids = {}, {}, {}, {}
    for row in previous:
        pid = _uuid(row["product_id"])
        key = _key(row)
        cards.setdefault(pid, dict(attributes={}, created_at=len(cards)))
        previous_ids[key] = pid
        data[key] = row
        entries[key] = Item(pid, _uuid(row["id"]), _uuid(row["supplier_id"]), row["facts"])
    if len(entries) != len(previous):
        raise ValueError("Повтор ключа предложения внутри одной серии")
    incoming = [(_key(r), r["facts"], {}) for r in batch]
    source = {}
    if batch:
        source = {
            "id": _uuid(batch[0]["source_id"]),
            "supplier_id": _uuid(batch[0]["supplier_id"]),
            "config": {"parser": batch[0].get("parser")},
        }
    # make_plan вызывает group_products, decision и conflict, включая особую пару ХОТПАЙП.
    # Нет правил скидок, ручных решений и ссылок 1С. Исторический XLSX сюда не подаётся.
    plan = make_plan(cards, entries, incoming, source, {}, {}, set(), set(), [])
    updated = []
    data.update((_key(r), r) for r in batch)
    for key, row in data.items():
        entry = entries[key]
        if entry.offer is None:
            pid = plan.targets[key]
        else:
            # transfer меняет UUID только через moves. В apply_batch product_id исключён из UPDATE.
            pid = plan.moves.get(entry.offer, previous_ids[key])
        updated.append(dict(row, product_id=pid, facts=entry.values))
    return plan, updated


def _partition(rows: list[dict]) -> set[frozenset]:
    parts = defaultdict(set)
    for row in rows:
        parts[str(row["product_id"])].add(str(row["id"]))
    return {frozenset(group) for group in parts.values()}


def _witness(rows: list[dict]) -> dict:
    """Поясняющая пара для конфликта. Общая оценка выше охватывает все строки."""
    for left, right in combinations(rows[:12], 2):
        if len(rows) > 2 and classify([left, right])["verdict"] not in _CONFLICT:
            continue
        a = Evidence.from_values(left["facts"], left["source_id"])
        b = Evidence.from_values(right["facts"], right["source_id"])
        direct = {r.values.get(k) for r in (a, b) for k in ("article", "mpn")}
        common = sorted(a.codes & b.codes & direct)
        checks = {code: decision(a, b, code, True) for code in common}
        return {
            "offers": [str(left["id"]), str(right["id"])],
            "conflict": conflict(a, b),
            "direct_codes": checks,
            "same_origin": [
                k
                for k in ("brand", "manufacturer")
                if a.values.get(k) and a.values[k] == b.values.get(k)
            ],
        }
    return {}


def _explain(rows: list[dict], result: dict, plan: Plan, count: int) -> tuple[str, str]:
    keys = [k for k in plan.reasons if k != "no_common_code"]
    if count == 1:
        decision = "match"
        detail = "group_products принял общие обозначения или подтверждённую маркировку"
        if len(rows) == 2 and all(
            (r["facts"].get("configuration_key") or "").startswith("xotpipe:") for r in rows
        ):
            decision = "xotpipe_pair"
            detail = "make_plan передал пару одного исполнения ХОТПАЙП в join_order_pairs"
        elif result["verdict"] in _CONFLICT:
            detail += ". Проверка conflict и decision не остановила выявленное расхождение"
        elif len({r["product_id"] for r in rows}) > 1:
            detail += ". Проверить охват candidate_products, preserve_existing и защиты связей"
    else:
        decision = "partial" if count < len(rows) else (keys[0] if keys else "no_common_code")
        if "ambiguous" in keys:
            detail = "group_products исключил промежуточную связь без всех попарных совпадений"
        elif "source_variants" in keys:
            detail = "decision отклонил различающиеся описания одной серии"
        elif "frequent_code" in keys:
            detail = "group_products ограничил слишком частое обозначение"
        elif keys:
            detail = "Причины отказа group_products / decision — " + ", ".join(sorted(keys))
        else:
            detail = "У group_products нет общей опоры по полному коду или маркировке"
            if any(r["facts"].get("configuration_key") for r in rows):
                detail += ". Evidence исключает код неполной комплектации"
    if len({r["source_id"] for r in rows}) > len({r["supplier_id"] for r in rows}):
        detail += ". Несколько серий продавца. decision сравнивает ID серий"
    if any((r.get("original_payload") or {}).get("_previous_product_id") for r in rows):
        detail += ". В исходной строке зарегистрирован предыдущий UUID"
    return decision, "Локальный прогон. " + detail


def _projection(rows: list[dict]) -> dict:
    """Стресс-сценарий. Разделяем конфликтные карточки, объединяем только целые доказанные группы."""
    members, eligible = defaultdict(list), defaultdict(list)
    for row in rows:
        members[str(row["product_id"])].append(row)
    projected = {}
    for pid, group in members.items():
        if len(group) > 1 and (verdict := classify(group))["verdict"] in _CONFLICT:
            for row in group:
                branch = verdict["subgroups"][str(row["id"])]
                projected[row["id"]] = _uuid(f"{pid}/{branch}")
        elif group[0].get("signature") and all(
            r["signature"] == group[0]["signature"] for r in group
        ):
            eligible[group[0]["signature"]].extend(group)
    split_count = len({projected.get(r["id"], r["product_id"]) for r in rows})
    for group in eligible.values():
        ids = {str(r["product_id"]) for r in group}
        if len(ids) > 1 and classify(group)["verdict"] in _SAME:
            projected.update((r["id"], min(ids)) for r in group)
    after = [dict(r, product_id=projected.get(r["id"], r["product_id"])) for r in rows]
    _, checked = _plan(after, [])
    return {
        "before": len(members),
        "after_stress_split": split_count,
        "after_strict_merge": len(_partition(after)),
        "stable_on_replan": _partition(checked) == _partition(after),
    }


def _publish(start: list[dict], rows: list[dict]) -> list[dict]:
    batches = defaultdict(list)
    for row in rows:
        batches[row["source_id"]].append(row)
    for batch in batches.values():
        _, start = _plan(start, batch)
    return start


def _scenarios(rows: list[dict]) -> dict[str, bool]:
    """Загружаем источники по очереди. Сравниваем группы по составу и повтор по UUID."""
    base = _publish([], rows)
    reverse = _publish([], rows[::-1])
    repeated = _publish(base, base)
    priced = _publish(base, [dict(r, facts=dict(r["facts"], price_with_vat=123)) for r in base])
    groups = _partition(base)
    sizes = Counter(r["product_id"] for r in base)
    sample = max(base, key=lambda r: sizes[r["product_id"]])
    changed = dict(sample, facts=dict(sample["facts"], execution="контрольная замена исполнения"))
    plan, updated = _plan(base, [changed])
    added = dict(sample, id="audit-offer", source_id="audit-source", supplier_id="audit-seller")
    _, enlarged = _plan(base, [added])
    links = {r["id"]: r["product_id"] for r in base}
    checks = {
        "reverse_same_partition": groups == _partition(reverse),
        "repeat_preserves_uuid": links == {r["id"]: r["product_id"] for r in repeated},
        "price_preserves_uuid": links == {r["id"]: r["product_id"] for r in priced},
        "execution_change_detected": _key(changed) in plan.changed,
        "extra_seller_preserves_partition": (
            groups == _partition([r for r in enlarged if r["id"] != added["id"]])
        ),
    }
    if sizes[sample["product_id"]] > 1:
        checks["new_execution_isolated"] = frozenset([str(sample["id"])]) in _partition(updated)
    return checks


def replay(rows: list[dict], result: dict, *, scenarios: bool = False) -> dict:
    """Текущее решение на локальном наборе. Причину исторического решения по нему не выводим."""
    ordered = sorted(rows, key=lambda r: (str(r.get("first_seen_at") or ""), str(r["id"])))
    plan, target = _plan(ordered, [])
    count = len(_partition(target))
    decision, explanation = _explain(ordered, result, plan, count)
    outcome = {
        "decision": decision,
        "explanation": explanation,
        "cards": count,
        "reproduced": _partition(target) == _partition(ordered),
        "reasons": dict(plan.reasons),
        "comparisons": plan.comparisons,
        "scenario": {},
    }
    if result["verdict"] in _CONFLICT:
        witness = _witness(ordered)
        outcome["witness"] = witness
        if (
            witness.get("same_origin")
            and "match" in witness["direct_codes"].values()
            and not witness["conflict"]
        ):
            outcome["explanation"] += (
                ". В контрольной паре conflict не выявил расхождения, "
                "decision принял полный код по ветке strong и same_origin"
            )
    if scenarios:
        outcome["scenario"] = _scenarios(ordered)
        outcome["projection"] = _projection(ordered)
    return outcome
