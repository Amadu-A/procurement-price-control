# app/domain/specification_candidates.py
"""Адресные условия для полнотекстового поля карточки и индексируемых артикулов."""

import re

from app.domain.characteristics import dictionary, key
from app.domain.specification_characteristic_matching import organization

MODEL = re.compile(
    r"(?<!\w)(?:[а-яa-z]{2,}[-/][\w./-]*\d[\w./-]*|[а-яa-z]{2,}\d+[\w./-]*)(?!\w)", re.I
)


def search_terms(row, facts):
    d = dictionary()
    by_role = {d.definitions[f["name"]].get("role"): f["value"] for f in facts}
    name = row["name"]
    codes = list(
        dict.fromkeys(
            x.rstrip(".,;")
            for x in (
                row.get("article", ""),
                by_role.get("model", ""),
                by_role.get("mark", ""),
                by_role.get("designation", ""),
                *(m[0] for m in MODEL.finditer(name)),
            )
            if len(x) >= 3 and not re.fullmatch(r"(?:ду|ру|dn|pn|гост)\d+", x, re.I)
        )
    )
    brand = organization(row.get("brand") or "")
    plans = [(name, ())] if len(name.strip()) >= 5 else []
    for code in codes[:4]:
        plans.append((code, ()))
    if mark := by_role.get("hose"):
        size = mark.rpartition("-")[2]
        plans.extend((label, (size,)) for label in ("металлорукав", "рукав металлический"))
    if cable := by_role.get("cable_mark"):
        stem = re.split(r"нг", cable, flags=re.I)[0]
        if re.fullmatch(r"[АК]?ВВГнг-LS", cable, re.I):
            plans.append((stem + "-нг ls", (by_role.get("cores", ""),)))
        plans.append((stem, (by_role.get("section", "").replace(".", ","),)))
        if "." in by_role.get("section", ""):
            plans.append((stem, (by_role["section"],)))
    kind = by_role.get("type", "")
    terms = [
        by_role[k]
        for k in ("dn", "pn", "steel", "thread", "standard", "diameter", "execution_number")
        if by_role.get(k)
    ]
    if kind and (terms or brand):
        forms = {
            "Счетчик воды": ["счетчик", "счётчик", "водосчетчик"],
            "Трубка Пито": ["пито"],
            "Датчик давления": ["датчик"],
            "Устройство отборное": ["пито"],
        }
        for stem in forms.get(kind, [kind]):
            if terms:
                plans.append((stem, tuple(terms[:2])))
            if brand:
                plans.append((stem, (brand,)))
    if brand:
        relation = next(
            (r for r in d.data["normalization"]["brand_relations"] if r["organization"] == brand),
            None,
        )
        plans.append(((relation["series"] if relation else brand), tuple(terms[:1])))
    return codes, list(
        dict.fromkeys(
            (key(a), tuple(key(t) for t in filters if t)) for a, filters in plans if len(a) >= 3
        )
    )[:10]
