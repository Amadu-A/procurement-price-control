# app/domain/specification_candidates.py
"""Адресные поисковые обозначения и их подтверждённые варианты для PostgreSQL."""

import re

from app.domain.characteristics import dictionary, key
from app.domain.energy_request import request as energy_request
from app.domain.kpsr_request import request as valve_request
from app.domain.specification_characteristic_matching import organization
from app.domain.specification_evidence import comparable
from app.domain.vzlet_ter import TYPE as METER

MODEL = re.compile(
    r"(?<!\w)(?:[а-яa-z]{2,}[-/][\w./-]*\d[\w./-]*|[а-яa-z]{2,}\d+[\w./-]*)(?!\w)", re.I
)
KINDS = {
    "счетчик воды": ("водосчетчик", "счетчик", "сч. воды"),
    "устройство отборное": ("пито", "устройство отборное"),
    "трубка пито": ("пито",),
    "шайба": ("шайба", "шайбы"),
    "гайка": ("гайка", "гайки"),
    "болт": ("болт", "болты"),
    "металлорукав": ("металлорукав", "рукав металлический"),
    "датчик давления": ("датчик",),
    "комплект термометров": ("термометр", "термометров"),
}


def token_pattern(text):
    pieces = re.findall(r"[а-яёa-z]+|\d+(?:[.,]\d+)?|[^\s\w]", key(text))
    parts = []
    for word in pieces:
        if word == "-":
            parts.append("[-‐‑–— ]*")
        elif word in {"м", "m"} and len(pieces) > 1:
            parts.append("[мm]")
        else:
            parts.append(
                re.escape(word).replace("е", "[её]").replace(r"\.", "[.,]")
                if any(c.isalnum() for c in word)
                else re.escape(word)
            )
    return r"(?<![[:alnum:]_])" + r"[[:space:]]*".join(parts) + r"(?![[:alnum:]_])"


def index_spellings(anchor):
    """Даёт GIN непрерывную основу слова или целые варианты короткого обозначения."""
    words = re.findall(r"[а-яa-z]{3,}", key(anchor))
    if words:
        stem = max(words, key=len)
        return {stem, stem.replace("е", "ё")}
    compact = re.sub(r"\s+", "", key(anchor))
    return {compact.replace("-", sep) for sep in ("-", " ", "‑", "–", "")}


def search_terms(row, facts):
    if explicit := valve_request(row) or energy_request(row):
        family, fields = explicit
        return [], dict(
            anchors=[family],
            hints=[],
            facts=[{k: f[k] for k in ("name", "value", "unit")} for f in fields],
        )
    d = dictionary()
    by_role = {d.definitions[f["name"]].get("role"): f["value"] for f in facts}
    codes = list(
        dict.fromkeys(
            x.rstrip(".,;")
            for x in (
                row.get("article", ""),
                *(by_role.get(r, "") for r in ("model", "mark", "designation", "hose")),
                *(m[0] for m in MODEL.finditer(row["name"])),
            )
            if len(x) >= 3 and not re.fullmatch(r"(?:ду|ру|dn|pn|гост)\d+", x, re.I)
        )
    )
    kind = key(by_role.get("type", ""))
    brand = organization(row.get("brand") or "")
    family = list(KINDS.get(kind, (kind,) if kind else ()))
    if kind == "окраска":
        family = ["эмаль", "краска"] if by_role.get("mark") else []
    anchors = list(codes)
    hints = list(codes)
    if mark := by_role.get("cable_mark"):
        for suffix in (
            mark,
            re.sub(r"нг-?", "-нг ", mark, flags=re.I),
            re.sub(r"нг-?", "нг", mark, flags=re.I),
        ):
            anchors.append(suffix)
            hints.append(suffix)
    if brand:
        relation = next(
            (r for r in d.data["normalization"]["brand_relations"] if r["organization"] == brand),
            {},
        )
        anchors.append(relation.get("series", brand))
        hints.extend([brand, *(relation[r] for r in ("manufacturer", "series") if r in relation)])
    hints.extend(family)
    for f in facts:
        role = d.definitions[f["name"]].get("role")
        value = comparable(f)[0]
        if role in {"dn", "pn"}:
            hints.extend(
                prefix + value for prefix in (("ду", "dn") if role == "dn" else ("ру", "pn"))
            )
        elif role in {"standard", "thread", "steel", "execution", "material", "series", "mark"}:
            hints.append(value)
    scalar = [
        dict(name=f["name"], value=f["value"], unit=f["unit"])
        for f in facts
        if kind == key(METER)
        or d.definitions[f["name"]].get("role")
        in {
            "type",
            "thread",
            "standard",
            "dn",
            "pn",
            "steel",
            "length",
            "pitch",
            "cores",
            "section",
            "nominal_flow",
            "max_flow",
            "material",
            "execution",
            "mark",
            "series",
        }
    ]
    # Специфическая модель/марка приоритетна, широкий род изделия нужен для типоразмеров без модели.
    specific = any(by_role.get(k) for k in ("model", "mark", "cable_mark", "hose")) or brand
    if (not specific or by_role.get("hose")) and family:
        anchors = family
    if kind == key(METER) and key(by_role.get("series", "")) == "тэр":
        anchors = ["ТЭР"]
    if not anchors:
        anchors.extend(re.findall(r"[\w-]{3,64}", row["name"])[:1])
    # Уточнение типа в скобках должно попадать в выдачу даже при избытке родовых названий.
    qualifiers = re.findall(r"\(([^()]*)\)", key(row["name"]))
    identifiers = codes or [
        term
        for term in family
        if term != kind
        and any(re.search(rf"(?<!\w){re.escape(term)}(?!\w)", part) for part in qualifiers)
    ]
    return codes, dict(
        anchors=list(dict.fromkeys(a for a in anchors if 3 <= len(a) <= 128)),
        hints=list(dict.fromkeys(h for h in hints if 2 <= len(h) <= 128)),
        identifiers=list(dict.fromkeys(c for c in identifiers if len(c) <= 128)),
        facts=scalar,
    )
