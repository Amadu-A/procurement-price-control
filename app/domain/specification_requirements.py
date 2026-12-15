# app/domain/specification_requirements.py
"""Основные признаки семейства, конструктивные ограничения и пояснения к оценке."""

import re

from app.domain.characteristics import dictionary, key
from app.domain.specification_characteristic_matching import canonical, contains
from app.domain.specification_evidence import comparable, designation_parts

# Проверяются только поля, которые относятся к одному изделию и одной коммерческой позиции.
IDENTITY = {
    "article",
    "brand",
    "maker",
    "organization",
    "model",
    "mark",
    "series",
    "designation",
    "cable_mark",
    "cores",
    "section",
    "hose",
    "hose_execution",
    "valve_ways",
    "purpose",
    "flow_range",
    "signal_range",
    "pressure_range",
    "pulse",
    "kit",
    "material_group",
}
MATERIAL_WORK = re.compile(r"\b(?:окраска|покраска|окрашивание)\b", re.I)
PAINT_MARK = re.compile(r"(?<![\w-])(?:КО|ПФ|ХВ|ЭП|АК|ГФ|ХС)[-‐‑]\d{2,5}[а-я]?(?![\w-])", re.I)
COLOR = re.compile(
    r"\b(?:RAL\s*\d{4}|(?:черн|бел|красн|син|зелен|ж[её]лт|сер|коричнев)\w*)\b", re.I
)


def source_requirements(row, facts):
    d = dictionary()
    wanted = list(facts)
    roles = {d.definitions[f["name"]].get("role"): key(f["value"]) for f in wanted}
    kind = roles.get("type", "")
    material = False
    problem = None
    specification = key(row["name"] + " " + (row.get("note") or ""))
    if "изготовление по месту" in specification or "изготовить по месту" in specification:
        problem = "Требуется изготовление по месту по проекту"
    elif "по чертежу" in specification or (
        kind in {"бобышка", "проставка", "устройство отборное"}
        and re.search(r"\bсм\.?\s+чертеж\b", specification)
    ):
        problem = "Для проверки конструкции требуется указанный чертёж"
    elif MATERIAL_WORK.search(row["name"]):
        mark = PAINT_MARK.search(row["name"])
        if not mark or key(row.get("unit") or "") not in {"кг", "г", "л"}:
            problem = "Работа по окраске: марка закупаемого материала или его количество в единицах материала не указаны"
        else:
            material = True
            # Конкретный вид материала дополнительно подтверждается собственным названием предложения.
            kind = "лакокрасочный материал"
            wanted = [f for f in wanted if f["name"] != d.roles["type"]]
            wanted.append(d.fact(d.roles["type"], kind)[0])
            if not roles.get("mark"):
                wanted.append(d.fact(d.roles["mark"], mark[0])[0])
            if color := COLOR.search(row["name"]):
                wanted.append(
                    d.fact(
                        "Цвет RAL" if color[0].upper().startswith("RAL") else "Цвет",
                        color[0][3:].strip() if color[0].upper().startswith("RAL") else color[0],
                    )[0]
                )
    elif (standard := roles.get("standard")) and (accuracy := roles.get("accuracy")):
        expected = d.data["normalization"]["standard_accuracy"].get(standard)
        if expected and key(expected) != accuracy.translate(str.maketrans("abc", "авс")):
            problem = (
                f"Противоречие исходной спецификации: указан класс точности {accuracy.upper()}, "
                f"а {standard.upper()} устанавливает класс {expected}"
            )
    # Исходная составная маркировка сохраняется в extraction. Для проверки достаточно её частей.
    wanted = [
        f
        for f in wanted
        if not (f["name"] == d.roles["designation"] and designation_parts(f["value"], kind))
    ]
    return wanted, kind, material, problem


def core_roles(kind):
    if kind == "лакокрасочный материал":
        return {"type", "mark"}
    return set(dictionary().data["normalization"]["match_core"].get(kind, ()))


def offer_evidence(offer, facts, requirements, desc):
    """Добавляет только проверяемые факты этого SKU и его нормативных обозначений."""
    d = dictionary()
    extra = []
    for f in facts:
        name, v, u = f["name"], f["value"], f["unit"]
        if name in {"Диаметр резьбы", "Резьба метиза"} and re.fullmatch(r"[МM]\d+", v, re.I):
            extra.append(d.fact(d.roles["thread"], v)[0])
        if name in {"Расход номинальный", "Расход максимальный"}:
            role = "nominal_flow" if name == "Расход номинальный" else "max_flow"
            extra.append(d.fact(d.roles[role], v, u)[0])
        if name == "Сгоны в комплекте" and key(v) == "да":
            extra.append(d.fact(d.roles["kit"], "с присоединением")[0])
        if name == d.roles["material"] or name == d.roles["steel"]:
            if grade := re.search(
                r"(?<!\w)(?:\d{1,2}[ХГ]\d{1,2}[А-ЯЁ\d]*|(?:Ст\.?\s*|сталь\s+)\d+|[aа][24](?=$|[-\s]))(?!\w)",
                v,
                re.I,
            ):
                extra.append(d.fact(d.roles["steel"], grade[0])[0])
    values = {f["name"]: comparable(f) for f in facts}
    lo = values.get("Расход минимальный")
    hi = values.get("Расход максимальный") or values.get(d.roles["max_flow"])
    if lo and hi and lo[1] == hi[1] == "м³/ч":
        extra.append(d.fact(d.roles["flow_range"], lo[0] + "–" + hi[0], lo[1])[0])
    documented = []
    source = []
    identity = canonical(
        " ".join(str(offer.get(k) or "") for k in ("name", "mpn", "brand", "manufacturer"))
    )
    for ref in d.data["normalization"]["manufacturer_facts"]:
        if any(contains(identity, b) for b in ref["brand"]) and any(
            contains(identity, canonical(m)) for m in ref["models"]
        ):
            documented.extend(d.fact(n, v, u)[0] for n, v, u in ref["facts"])
            source.append(ref["source"])
    if requirements.get("type") == "шайба":
        for f in [*facts, *extra]:
            if f["name"] == d.roles["thread"] and (
                m := re.fullmatch(r"[МM](\d+)", f["value"], re.I)
            ):
                extra.append(d.fact(d.roles["diameter"], m[1], "мм")[0])
    return extra, source, documented


def construction_conflict(kind, req, available, desc):
    if (
        kind == "гайка"
        and req.get("material_group") == "25"
        and any(
            re.search(r"\bуглеродист\w*\s+стал", value)
            for value, _ in available.get("Материал", ())
        )
    ):
        return "Указана углеродистая сталь. Для группы 25 по ГОСТ 1759.0 требуется 13Х11Н2В2МФ"
    if kind == "шайба" and req.get("standard") == "гост 11371-78":
        if re.search(
            r"\b(?:увеличенн|кузовн|пружинн|стопорн|гровер|зубчат|тарельчат)\w*", key(desc)
        ):
            return "Требуется плоская шайба нормального ряда по ГОСТ 11371-78, указана другая конструкция"
        nominal = req.get("diameter")
        hole = dictionary().data["normalization"]["washer_holes_a_mm"].get(nominal)
        actual = available.get("Внутренний диаметр")
        if req.get("accuracy") in {"а", "a"} and actual and hole and actual != {(hole, "мм")}:
            return f"Внутренний диаметр шайбы {', '.join(v + ' ' + u for v, u in sorted(actual))}; для класса А М{nominal} по ГОСТ 11371-78 требуется {hole} мм"
    return None


def comment(row, kind, missing, material):
    if kind == "фланец" and len(missing) == 1 and missing[0]["name"] == "Марка стали":
        grade = missing[0]["required_value"]
        base = row["name"]
        for fact in re.finditer(r"(?:сталь\s+|ст\.?\s*)\d+[А-Яа-яA-Za-z\d]*", base, re.I):
            base = base.replace(fact[0], "").strip(" ,")
        return f"Найден {base[:1].lower() + base[1:]}. Марка стали поставщиком не указана. Перед закупкой необходимо подтвердить {grade}"
    notes = (
        ["Рассчитана стоимость материала. Работы по окраске в сумму не входят."] if material else []
    )
    if missing:
        labels = [
            m["name"] + (" " + str(m["required_value"]) if m["required_value"] else "")
            for m in missing
        ]
        notes.append("Перед закупкой необходимо подтвердить: " + ", ".join(labels) + ".")
    return " ".join(notes)
