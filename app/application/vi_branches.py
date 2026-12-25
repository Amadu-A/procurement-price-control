# app/application/vi_branches.py
"""Выбор глубины обхода по фактам одного снимка, без копирования наборов SKU."""

from collections import Counter, defaultdict


def topology(rows, counts, container):
    by_id = {}
    for row in rows:
        key = row["node"]
        if key == container:
            continue
        path = row["path"][int(bool(container)) :]
        by_id[key] = dict(
            node=key,
            parent=None if row["parent"] == container else row["parent"],
            path=path,
            term=path[-1],
            direct_skus=counts.get(key, 0),
            subtree=counts.get(key, 0),
        )
    for node in sorted(by_id.values(), key=lambda r: -len(r["path"])):
        if node["parent"]:
            by_id[node["parent"]]["subtree"] += node["subtree"]
    return list(by_id.values())


def page_end(position, count, size, repeated, edge=None, gap=None):
    if repeated:
        return "repeated"
    if count == size:
        return None
    if gap is not None and position <= gap:
        return "gap"
    if edge and position + count == edge:
        return "visible_edge"
    return "checked" if position + count else "empty"


def choose(nodes, direct, hits, streams, policy, memory):
    """Входные счётчики строятся по уникальному SKU. Один SKU относится к одному ID."""
    children = defaultdict(list)
    by_id = {r["node"]: r for r in nodes}
    totals = defaultdict(Counter)
    own = Counter()
    volume = Counter()
    for k, node in by_id.items():
        children[node["parent"]].append(k)
        totals[k].update(direct.get(k, {}))
    proven = {}
    for k in sorted(by_id, key=lambda k: -len(by_id[k]["path"])):
        x = totals[k]
        totals[by_id[k]["parent"]].update(x)
        proven[k] = bool(
            x["seen"] and not x["missing"] and not x["lost"] and all(proven[c] for c in children[k])
        )
    for term, key, count in hits:
        volume[term] += count
        while key in by_id:
            if by_id[key]["term"] == term:
                own[key] += count
            key = by_id[key]["parent"]
    edge = policy.get("edge")
    useful = policy.get("desc", False)
    plan = {}
    decisions = {}

    # Нельзя подтвердить неизвестную пустую ветвь только отсутствием строк в XML.
    def visit(k, covered=False):
        node = by_id[k]
        t = node["term"]
        kids = children[k]
        prev = memory.get(k, {})
        all_hits = totals[k]
        direct_counts = direct.get(k, {})
        own_gap = direct_counts.get("missing", 0) + direct_counts.get("lost", 0)
        empty_children = sum(not totals[c]["seen"] for c in kids)
        stats = dict(
            all_hits,
            own=own[k],
            foreign=volume[t] - own[k],
            other=all_hits["seen"] - own[k],
            empty_children=empty_children,
            direct_missing=own_gap,
            depth=len(node["path"]),
        )
        asc = streams.get((t, "asc"))
        desc = streams.get((t, "desc"))
        truncated = asc in ("visible_edge", "gap", "repeated", "round_boundary")
        large = bool(kids and edge and (node["subtree"] > edge or prev.get("cut")))
        stats.update(
            asc=asc,
            desc=desc,
            cut=truncated or large,
            own_useless=bool(asc and truncated and not own[k]),
        )

        def record(state, reason):
            decisions[k] = dict(node=k, state=state, reason=reason, metrics=stats)
            return state

        def ask(side, priority):
            key = t, side
            if not streams.get(key):
                plan[key] = min(priority, plan.get(key, priority))

        if covered:
            for c in kids:
                visit(c, True)
            return record("covered", "Подтверждено в выдаче старшего узла")
        if not asc and not large:
            ask("asc", 1)
            return record("pending", "Проверка прямой выдачи")
        if large and not asc and own_gap and not prev.get("own_useless"):
            # Пропущенные собственные позиции нельзя приписать потомкам.
            ask("asc", 2)
        if (
            (
                truncated
                or large
                or (not kids and asc == "checked" and own_gap and prev.get("gain", 0) > 0)
            )
            and useful
            and (not kids or own_gap or t in policy.get("controls", ()))
        ):
            if prev.get("gain") != 0 or t in policy.get("controls", ()):
                ask("desc", -3 if t in policy.get("controls", ()) else 2)
        if (
            asc in ("empty", "checked")
            and proven[k]
            and (
                not kids
                or all(
                    totals[c]["seen"] > 1 or streams.get((by_id[c]["term"], "asc")) == "checked"
                    for c in kids
                )
            )
        ):
            for c in kids:
                visit(c, True)
            return record("verified", "Все контрольные SKU найдены, подтверждены дочерние ветви")
        if kids:
            reason = (
                "Усечение или крупное поддерево"
                if truncated or large
                else "Нет доказательств покрытия всех потомков"
            )
            states = []
            for c in kids:
                known = proven[c] and totals[c]["seen"] > 1
                states.append(visit(c, known and (by_id[c]["term"], "asc") not in streams))
            if own_gap:
                reason += ". Остались собственные позиции"
            if not own_gap and all(s in ("covered", "verified", "resolved") for s in states):
                return record("resolved", reason)
            return record("split", reason)
        if (t, "desc") in plan:
            return record("pending", "Проверка обратной выдачи")
        if asc == "empty" and not all_hits["missing"] and not all_hits["lost"]:
            return record("empty", "Пустой ответ без подтверждения присутствия товаров")
        if truncated:
            return record(
                "partial", f"Конечная ветвь · {asc} · desc {desc or 'нет доказанного прироста'}"
            )
        return record("partial", f"Нет подтверждения всех SKU · {asc}")

    for k in children[None]:
        visit(k)
    return decisions, plan
