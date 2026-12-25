# app/application/vi_probes.py
"""Сравнение парных проб. Дальние страницы не участвуют в движении курсора."""

import csv
import hashlib
from collections import defaultdict
from decimal import Decimal
from io import StringIO


def probe_summary(rows, archive):
    pages = defaultdict(dict)
    seen = defaultdict(set)
    by_side = defaultdict(set)
    records = []
    for r in rows:
        term, side, pos = r["term"], r["direction"], r["position"]
        key = term, side
        items = r["products"]
        skus = [str(item["sku"]) for item in items]
        unique = set(skus)
        prices = [
            Decimal(str(p["prices"]["price"]))
            for p in items
            if (p.get("prices") or {}).get("price") is not None
        ]
        pairs = list(zip(prices, prices[1:], strict=False))
        digest = hashlib.sha256("|".join(skus).encode()).hexdigest()
        record = dict(
            term=term,
            sort=side,
            offset=pos,
            http=r["http"],
            observed=r["observed"],
            ms=r["ms"],
            network_ms=r.get("network_ms"),
            rows=len(items),
            unique=len(unique),
            new=len(unique - seen[key]),
            first=skus[0] if skus else "",
            last=skus[-1] if skus else "",
            fingerprint=digest,
            price_min=min(prices, default=None),
            price_max=max(prices, default=None),
            missing_price=len(items) - len(prices),
            ties=sum(a == b for a, b in pairs),
            inversions=sum(a > b if side == "asc" else a < b for a, b in pairs),
            overlap=len(unique & seen[key]),
            archived_asc=len(unique & archive.get(term, set())),
            repeat_of=next((p for p, u in pages[key].items() if unique and u == unique), None),
            request=r["request"],
            source="OpenAPI /v1/products",
        )
        records.append(record)
        pages[key][pos] = unique
        seen[key].update(unique)
        if r["http"] == 200:
            by_side[key].add(pos)
    buf = StringIO()
    for r in records:
        a, b = (pages[r["term"], s].get(r["offset"], set()) for s in ("asc", "desc"))
        r["pair_overlap"] = len(a & b)
    if records:
        writer = csv.DictWriter(buf, fieldnames=records[0])
        writer.writeheader()
        writer.writerows(records)
    result = {}
    for term in sorted({k[0] for k in pages}):
        a, b = (seen[term, s] for s in ("asc", "desc"))
        old = archive.get(term, set())
        boundaries = []
        gaps = {}
        for side in ("asc", "desc"):
            series = sorted(
                (r for r in records if r["term"] == term and r["sort"] == side),
                key=lambda r: r["offset"],
            )
            for index, row in enumerate(series):
                if row["rows"] or not index:
                    continue
                pos = row["offset"]
                if any(r["new"] for r in series[index + 1 :]):
                    gaps[side] = pos
                    break
                prev = series[index - 1]
                if (
                    pos == prev["offset"] + prev["rows"]
                    and pos
                    and pos in by_side[term, side]
                    and len(series) - index >= 3
                    and prev["rows"] == rows[0]["size"]
                ):
                    boundaries.append(pos)
                break
        result[term] = dict(
            asc=len(a),
            desc=len(b),
            intersection=len(a & b),
            gain=len(b - a),
            archived_asc=len(old),
            gain_over_union=len(b - a - old),
            intersection_with_union=len(b & (a | old)),
            gaps=gaps,
            edge=boundaries[0] if len(boundaries) == 2 and len(set(boundaries)) == 1 else None,
            http=sum(r["term"] == term for r in records),
        )
    return buf.getvalue(), result
