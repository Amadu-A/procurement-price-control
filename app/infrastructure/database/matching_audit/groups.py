# app/infrastructure/database/matching_audit/groups.py
"""Сверка групп и проверка сценариев без записи в каталог."""

import csv
import json
from collections import Counter, defaultdict
from contextlib import ExitStack
from decimal import Decimal
from pathlib import Path

from app.infrastructure.database.matching_audit.proof import classify
from app.infrastructure.database.matching_audit.replay import components, replay

SAME = {"price_only", "commercial", "technical_repeat", "same"}
CONFLICT = {"mixed", "conflict"}
SCOPES = ("same_supplier", "false_merges", "missed_merges")
MEMBER_FIELDS = """group subgroup product_id id supplier_id supplier source_id source parser
    source_item_key price_list_id item_id sheet_name row_number original_name original_manufacturer
    manufacturer brand supplier_article mpn_raw sku ens_number jde_number mpn series model
    configuration_key execution dimensions unit price currency price_date price_status tariffs
    package delivery_mode manufacturing_group terms version_id flags verdict reason evidence""".split()
GROUP_FIELDS = """scope group selection products suppliers members pairs verdict reason flags
    decision explanation cards reproduced reasons comparisons witness stale_field history bridge_changes""".split()


def size(n: int) -> str:
    for bound, name in [(2, "2"), (3, "3"), (5, "4–5"), (10, "6–10"), (50, "11–50")]:
        if n <= bound:
            return name
    return ">50"


def encode(value):
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(
            value, ensure_ascii=False, default=str, sort_keys=True, separators=(",", ":")
        )
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


class Output:
    def __init__(self, stack: ExitStack, path: Path, columns: list[str]):
        self.fields = columns
        self.writer = csv.writer(
            stack.enter_context(path.open("w", encoding="utf-8-sig", newline=""))
        )
        self.writer.writerow(columns)

    def add(self, data: dict, **extra):
        self.writer.writerow([encode(extra.get(k, data.get(k))) for k in self.fields])


def bucket():
    return dict(
        groups=0,
        rows=0,
        extras=0,
        pairs=0,
        max_size=0,
        one_source=0,
        many_sources=0,
        same_seller=0,
        cross_seller=0,
        sizes=Counter(),
        verdicts=Counter(),
        flags=Counter(),
        decisions=Counter(),
        both_numeric=0,
        one_numeric=0,
        no_numeric=0,
        different_numeric=0,
        with_history=0,
        bridge_changes=0,
        stale_field=0,
        combinations=Counter(),
    )


def accumulate(out: dict, rows: list[dict], info: dict):
    n = len(rows)
    out["groups"] += 1
    out["rows"] += n
    out["extras"] += n - 1
    out["pairs"] += n * (n - 1) // 2
    out["max_size"] = max(n, out["max_size"])
    out["one_source" if len({r["source_id"] for r in rows}) == 1 else "many_sources"] += 1
    out["same_seller" if info["suppliers"] == 1 else "cross_seller"] += 1
    out["sizes"][size(n)] += 1
    out["verdicts"][info["verdict"]] += 1
    out["flags"].update(info["flags"])
    out["decisions"][info["decision"]] += 1
    out["with_history"] += bool(info["history"])
    for k in ("bridge_changes", "stale_field"):
        out[k] += int(info[k])
    values = [Decimal(r["price"]) for r in rows if r["price"] and r["price_status"] == "numeric"]
    out["both_numeric" if len(values) == n else "one_numeric" if values else "no_numeric"] += 1
    out["different_numeric"] += len(set(values)) > 1
    labels = sorted(
        set(info["flags"])
        & {
            "delivery_mode",
            "manufacturing_group",
            "package",
            "dimensions",
            "sheet_name",
            "series",
            "execution",
            "mpn",
            "supplier_article",
            "model",
            "price",
            "price_status",
        }
    )
    out["combinations"]["+".join(labels) or "other"] += 1


def evidence(rows: list[dict], history: list[dict]):
    result = classify(rows)
    plan = replay(rows, result)
    bridge = False
    if history:
        extended = rows + history
        bridge = replay(extended, classify(extended))["cards"] == 1 and plan["cards"] > 1
    codes = {
        str(r[k]).casefold()
        for r in rows
        for k in ("mpn", "supplier_article", "mpn_raw")
        if r.get(k)
    }
    stale = any(str(r["card_mpn"]).casefold() not in codes for r in rows if r.get("card_mpn"))
    return dict(
        **result,
        **plan,
        products=len({r["product_id"] for r in rows}),
        suppliers=len({r["supplier_id"] for r in rows}),
        members=len(rows),
        pairs=len(rows) * (len(rows) - 1) // 2,
        stale_field=stale,
        bridge_changes=bridge,
        history=[[r["id"], r["source"], r["source_item_key"], r["original_name"]] for r in history],
    )


def compare(rows: list[dict], after: dict):
    """Сравнимы только одинаковые полностью определённые базы и конкретный тариф."""
    if not all(r["price"] and r["price_basis_known"] for r in rows):
        return None
    if len({(r["terms"], r["unit"], r["package"], r["price_date"]) for r in rows}) != 1:
        return None

    def minima(ids):
        groups = defaultdict(list)
        for row in rows:
            groups[ids[row["id"]]].append(Decimal(row["price"]))
        return sorted(min(group) for group in groups.values())

    return minima({r["id"]: r["product_id"] for r in rows}), minima(after)


def stress(data, edges, splits, merges, output):
    risk = dict(
        conflict_cards=len(splits),
        merge_cards=len(merges),
        merge_groups=len(edges),
        split_delta=0,
        merge_delta=0,
        delta_multi=0,
        price_comparable=0,
        price_changed=0,
        components=0,
        scenarios=defaultdict(Counter),
        unstable=0,
        offers=0,
    )
    affected = splits | merges
    for part in components((r for r in data.values() if r["product_id"] in affected), edges):
        result = classify(part)
        plan = replay(part, result, scenarios=True)
        risk["components"] += 1
        risk["offers"] += len(part)
        projection = plan["projection"]
        risk["split_delta"] += projection["after_stress_split"] - projection["before"]
        risk["merge_delta"] += projection["after_strict_merge"] - projection["after_stress_split"]
        risk["unstable"] += not projection["stable_on_replan"]
        for key, value in plan["scenario"].items():
            risk["scenarios"][key]["ok" if value else "fail"] += 1
        before = defaultdict(set)
        after = defaultdict(set)
        ids = {}
        for row in part:
            pid = row["product_id"]
            before[pid].add(row["supplier_id"])
            key = result["subgroups"][row["id"]] if pid in splits else row["signature"]
            after[key].add(row["supplier_id"])
            ids[row["id"]] = key
        risk["delta_multi"] += sum(len(s) > 1 for s in after.values()) - sum(
            len(s) > 1 for s in before.values()
        )
        price = compare(part, ids)
        if price:
            risk["price_comparable"] += 1
            risk["price_changed"] += price[0] != price[1]
        output.add(
            plan, products=sorted(before), offers=sorted(ids), projection=projection, minima=price
        )
    return risk


def analyse(folder, stats, data, blocks, history, controls):
    by_product = defaultdict(list)
    for row in data.values():
        by_product[row["product_id"]].append(row)
    stats["vendors"] = defaultdict(bucket)
    stats["scopes"] = {s: bucket() for s in SCOPES}
    stats["top"] = []
    stats["examples"] = []
    samples = Counter()
    splits = set()
    signatures = defaultdict(list)
    with ExitStack() as stack:

        def output(key, fields):
            return Output(stack, folder / (key + ".csv"), fields)

        streams = {s: output(s, MEMBER_FIELDS) for s in SCOPES}
        index = output("groups", GROUP_FIELDS)
        checks = output("controls", MEMBER_FIELDS)
        simulations = output(
            "components",
            "products offers decision explanation reasons scenario projection minima".split(),
        )

        def group(scope, rows, selection):
            key = scope[0].upper() + str(stats["scopes"][scope]["groups"] + 1)
            old = history.get(rows[0]["product_id"], []) if scope == "false_merges" else []
            info = evidence(rows, old)
            accumulate(stats["scopes"][scope], rows, info)
            index.add(info, scope=scope, group=key, selection=selection)
            for row in rows:
                streams[scope].add(
                    row,
                    group=key,
                    subgroup=info["subgroups"][row["id"]],
                    verdict=info["verdict"],
                    reason=info["reason"],
                    flags=info["flags"],
                )
            sample = (scope, info["verdict"])
            title = dict(
                scope=scope,
                group=key,
                supplier=rows[0]["supplier"],
                names=[r["original_name"] for r in rows],
                verdict=info["verdict"],
                reason=info["reason"],
                explanation=info["explanation"],
            )
            if samples[sample] < 2 and len(rows) <= 4:
                stats["examples"].append(title)
                samples[sample] += 1
            if scope == "same_supplier":
                accumulate(stats["vendors"][rows[0]["supplier"]], rows, info)
                if len(stats["top"]) < 30 or len(rows) > len(stats["top"][-1]["names"]):
                    stats["top"].append(title)
                    stats["top"].sort(key=lambda g: -len(g["names"]))
                    del stats["top"][30:]
            if scope != "missed_merges" and info["verdict"] in CONFLICT:
                splits.add(rows[0]["product_id"])

        for pid, rows in sorted(by_product.items()):
            ordered = sorted(rows, key=lambda r: r["id"])
            sellers = defaultdict(list)
            for row in ordered:
                sellers[row["supplier_id"]].append(row)
                if pid in controls:
                    checks.add(row, group=pid)
            for seller in sellers.values():
                if len(seller) > 1:
                    group("same_supplier", seller, "product_id+supplier_id")
            if len(sellers) > 1:
                group("false_merges", ordered, "product_id")
            if (
                ordered[0]["signature"]
                and len({r["signature"] for r in ordered}) == 1
                and pid not in splits
            ):
                signatures[ordered[0]["signature"]].extend(ordered)
        edges = []
        merges = set()
        existing = {tuple(ids) for _, ids in blocks}
        for rows in signatures.values():
            pids = {r["product_id"] for r in rows}
            if len(pids) < 2 or classify(rows)["verdict"] not in SAME:
                continue
            ids = sorted(r["id"] for r in rows)
            edges.append(ids)
            merges.update(pids)
            if tuple(ids) not in existing:
                blocks.append(("full_signature", ids))
        for pos, (label, ids) in enumerate(blocks):
            group("missed_merges", [data[k] for k in ids], label)
            if (pos + 1) % 10000 == 0:
                print("Разные карточки", pos + 1, "/", len(blocks), flush=True)
        stats["risk"] = stress(data, edges, splits, merges, simulations)
    same = stats["scopes"]["same_supplier"]
    multi = stats["scopes"]["false_merges"]
    totals = stats["active"]
    totals.update(
        extras=same["extras"], multi=multi["groups"], pairs=totals["offers"] - same["extras"]
    )
    if totals["pairs"] - totals["products"] != sum(
        len({r["supplier_id"] for r in rows}) - 1 for rows in by_product.values()
    ):
        raise RuntimeError("Нарушена арифметика предложений")
    return splits, merges
