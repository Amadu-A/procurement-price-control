# app/domain/term_seed.py
"""План загрузки снимка без автоматического одобрения сгенерированных синонимов."""

import json
from pathlib import Path

from app.domain.terms import key, stable

RESOURCE = Path(__file__).resolve().parents[1] / "resources/product_characteristics.json"
POLICY = RESOURCE.with_name("characteristic_policy.json")


def plan(data, policy):
    defs = {}
    aliases = {}
    for item in data["characteristics"]:
        n = key(item["name"])
        if not n or n in defs:
            raise ValueError("Повтор канонического имени " + item["name"])
        defs[n] = dict(
            id=stable("definition", n),
            name=item["name"],
            norm=n,
            area="",
            status="active",
            source="json",
            spec={k: v for k, v in item.items() if k not in ("name", "aliases")},
        )
    rejected = []

    def add(name, d, source, active, relation="alias", role="", scope=""):
        n = key(name)
        if n == d["norm"]:
            return
        if n in defs or n in aliases and aliases[n]["definition_id"] != d["id"]:
            rejected.append(name)
            return
        if n in aliases and (not active or aliases[n]["status"] == "active"):
            return
        aliases[n] = dict(
            id=stable("alias", n, d["id"]),
            definition_id=d["id"],
            name=name,
            norm=n,
            area="",
            source=source,
            method=source,
            relation=relation,
            role=role,
            scope=scope,
            status="active" if active else "pending",
        )

    for item in data["characteristics"]:
        name = item["name"]
        d = defs[key(name)]
        trusted = policy["verified"].get(name, [])
        for alias in [*trusted, *item["aliases"]]:
            first, sep, last = alias.partition(" ")
            short = bool(
                sep
                and first in policy["abbreviations"]
                and policy["abbreviations"][first] + " " + last == name
            )
            add(
                alias,
                d,
                "v22" if alias in trusted else "abbreviation" if short else "json",
                alias in trusted or short,
            )
    missing = []
    for name, parent, role, scope in policy["general"]:
        n = key(name)
        if n in defs:
            continue
        if d := defs.get(key(parent)):
            add(name, d, "general", True, "general", role, scope)
        else:
            missing.append(name)
            defs[n] = dict(
                id=stable("definition", n),
                name=name,
                norm=n,
                area="",
                status="pending",
                source="general",
                spec=dict(
                    role=role,
                    scope=scope,
                    value_type="literal",
                    units=[],
                    canonical_unit=None,
                    proposed_parent=parent,
                ),
            )
    return dict(
        definitions=list(defs.values()),
        aliases=list(aliases.values()),
        conflicts=rejected,
        missing=missing,
        duplicates=policy["duplicates"],
        normalization=data["normalization"],
        version=data["version"],
        policy=policy["version"],
        spellings=sum(len(d["aliases"]) for d in data["characteristics"]),
    )


def seed(path=RESOURCE):
    return plan(json.loads(path.read_text("utf8")), json.loads(POLICY.read_text("utf8")))


def active_data(snapshot):
    aliases = {}
    for a in snapshot["aliases"]:
        if a["status"] == "active" and not a["area"] and a["relation"] == "alias":
            aliases.setdefault(str(a["definition_id"]), []).append(a["name"])
    return dict(
        version=snapshot["version"],
        normalization=snapshot["normalization"],
        characteristics=[
            dict(**d["spec"], name=d["name"], aliases=aliases.get(str(d["id"]), []))
            for d in snapshot["definitions"]
            if d["status"] == "active"
        ],
    )
