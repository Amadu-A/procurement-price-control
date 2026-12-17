# scripts/characteristic_dictionary.py
"""Дополняет словарь обследованными именами из JSONL и проверяет результат перед публикацией."""

import argparse
import json
from collections import defaultdict
from pathlib import Path

from app.domain.characteristics import Dictionary, key
from app.domain.term_seed import RESOURCE


def extend(data, observations):
    vocabulary = Dictionary(data)
    groups = defaultdict(list)
    for row in observations:
        raw = row["name"]
        if raw and raw.strip():
            term = vocabulary.find(raw, row.get("unit"))
            groups[key(term.name if term else raw)].append(row)
    result = {key(d["name"]): d for d in data["characteristics"]}
    for k, rows in sorted(groups.items()):
        names = sorted({r["name"].strip() for r in rows})
        units = sorted({vocabulary.unit(r["unit"])[0] for r in rows if r["unit"]})
        if k in result:
            d = result[k]
            d["aliases"] = sorted(set(d["aliases"]) | (set(names) - {d["name"]}))
            others = set(units) - set(d["units"])
            if others:
                d["observed_other_units"] = sorted(set(d.get("observed_other_units", [])) | others)
            continue
        numeric = all(r["numbers"] == r["n"] for r in rows)
        families = {vocabulary.unit(u)[1] for u in units}
        typed = numeric and len(families) <= 1 and bool(units) and all(r["unit"] for r in rows)
        result[k] = {
            "name": names[0],
            "aliases": names[1:],
            "value_type": "number" if typed else "literal",
            "units": units,
            "canonical_unit": units[0] if typed else None,
        }
    data["characteristics"] = sorted(result.values(), key=lambda x: key(x["name"]))
    Dictionary(data)
    return data


def write_dictionary(path, data):
    parts = [
        json.dumps(x, ensure_ascii=False, separators=(",", ":")) for x in data["characteristics"]
    ]
    head = json.dumps(
        {k: v for k, v in data.items() if k != "characteristics"}, ensure_ascii=False, indent=2
    )
    path.write_text(
        head[:-2] + ',\n  "characteristics": [\n    ' + ",\n    ".join(parts) + "\n  ]\n}\n",
        encoding="utf8",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", nargs="+", type=Path)
    parser.add_argument("--base", type=Path, default=RESOURCE)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    observations = (
        json.loads(line)
        for path in args.inventory
        for line in path.read_text(encoding="utf8").splitlines()
        if line.strip()
    )
    write_dictionary(
        args.output, extend(json.loads(args.base.read_text(encoding="utf8")), observations)
    )
