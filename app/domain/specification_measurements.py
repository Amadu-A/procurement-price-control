# app/domain/specification_measurements.py
"""Значения с контекстом, ограничениями и проверяемыми фрагментами обеих сторон."""

import re
from decimal import Decimal
from html import unescape

NUMBER = r"\d{1,9}(?:[.,]\d{1,6})?"
OP = r"(?:не менее|не более|от|до|около|ок\.|ориент\.|>=|<=|≥|≤|[<>~])?"
PAIR = rf"{NUMBER}(?:\s*(?:…|\.{{2,3}}|[-–—/])\s*\+?{NUMBER})?"
MEASURE = re.compile(
    rf"(?<![\d.,])({OP})\s*\+?({PAIR})\s*(м[³3]/ч|мм[²2]|квт|вт|кв|ка|ма|мм|см|[ав]|°\s*[cс])\b",
    re.I,
)


def normalized(text):
    return unescape(str(text or "")).casefold().replace("ё", "е").replace("комплектект", "комплект")


def operator(prefix):
    return {
        "не менее": ">=",
        "от": ">=",
        "≥": ">=",
        "не более": "<=",
        "до": "<=",
        "≤": "<=",
        "около": "~",
        "ок.": "~",
        "ориент.": "~",
    }.get(normalized(prefix), prefix or "=")


def fact(role, raw, value, unit=None, op="=", quote=None):
    return dict(
        role=role,
        original=str(raw),
        value=str(value),
        unit=unit,
        operator=op,
        evidence=quote or str(raw),
    )


def numeric(role, raw, unit, quote, op="=", scale=1):
    values = [
        format((Decimal(v.replace(",", ".")) * scale).normalize(), "f")
        for v in re.findall(NUMBER, raw)
    ]
    if len(values) > 1:
        op = "one_of" if "/" in raw else "about_range" if op == "~" else "range"
    return fact(role, raw, "|".join(values), unit, op, quote)


def measurements(text, family):
    """Отделяет размеры от сечений, назначение цепи от номинала, управление от силовой части."""
    facts = []
    dims = rf"({OP})\s*({NUMBER}(?:\s*[×хx*]\s*{NUMBER}){{1,2}})\s*(мм|см)?(?![\d²])"
    spans = []
    for m in re.finditer(dims, text, re.I):
        if family == "провод":
            continue
        spans.append(m.span())
        axes = re.match(
            r"\s*\(?([вшгд]\s*[×хx]\s*[вшгд]\s*[×хx]\s*[вшгд])\)?", text[m.end() :], re.I
        )
        labels = re.findall("[вшгд]", axes[1].lower()) if axes else []
        for i, v in enumerate(re.findall(NUMBER, m[2])):
            role = "ось " + (labels[i] if labels else str(i + 1))
            facts.append(
                numeric(
                    role,
                    v,
                    "мм",
                    text[m.start() : m.end() + (axes.end() if axes else 0)].strip(),
                    operator(m[1]),
                    10 if normalized(m[3]) == "см" else 1,
                )
            )
    for m in MEASURE.finditer(text):
        if any(a <= m.start(2) < b for a, b in spans):
            continue
        before = normalized(text[: m.start(2)])
        segment = re.split(r"[,;]", before)[-1]
        unit = normalized(m[3]).replace(" ", "")
        role, base, scale = {
            "ма": ("утечка", "мА", 1),
            "ка": ("отключение", "кА", 1),
            "а": ("ток", "А", 1),
            "кв": ("напряжение", "В", 1000),
            "в": ("напряжение", "В", 1),
            "квт": ("мощность", "Вт", 1000),
            "вт": ("мощность", "Вт", 1),
            "мм²": ("сечение", "мм²", 1),
            "мм2": ("сечение", "мм²", 1),
            "см": ("размер", "мм", 10),
            "мм": ("размер", "мм", 1),
            "°с": ("температура", "°C", 1),
            "°c": ("температура", "°C", 1),
            "м3/ч": ("расход", "м³/ч", 1),
            "м³/ч": ("расход", "м³/ч", 1),
        }[unit]
        if role == "размер" and (
            scope := re.search(
                r"\b(?:толщин[аы]\s+(?:рам[аы]|стал[ьи])|рама|сталь)\s*[:=]?\s*$",
                text[: m.start()],
                re.I,
            )
        ):
            item = numeric(
                "толщина", m[2], base, text[scope.start() : m.end()], operator(m[1]), scale
            )
            item["scope"] = "рама" if "рам" in scope[0].casefold() else "сталь"
            facts.append(item)
            continue
        if role == "размер":
            if re.search(r"(?:[øфd]|диаметр\w*)\s*$", segment) or family in {
                "кнопка",
                "индикатор",
                "переключатель",
            }:
                role = "диаметр"
            elif "высот" in segment:
                role = "высота"
            elif "сталь" in segment:
                role = "толщина"
        if role in {"напряжение", "ток"}:
            if "катуш" in segment:
                role += " катушки"
            elif "расцепител" in segment:
                role += " расцепителя"
            elif "вход" in segment:
                role += " входа"
            elif "выход" in segment:
                role += " выхода"
            elif family == "провод" and re.search("цеп|для|питани", segment):
                role += " цепи"
            elif family == "реле" and role == "ток":
                role += " контактов"
        if role == "температура" and "уставк" in segment:
            role = "уставка"
        if family == "питание" and role == "ток" and "выход" in before:
            role = "ток выхода"
        facts.append(numeric(role, m[2], base, m[0].strip(), operator(m[1]), scale))
    return facts


def satisfies(req, got):
    if req["unit"] != got["unit"] or got["operator"] in {"~", "about_range"}:
        return "unknown"
    a, b = req["value"], got["value"]
    op = req["operator"]
    if a == b and op == got["operator"]:
        return "equal"
    if op in ("~", "about_range"):
        return "unknown"
    if got["operator"] not in {"=", "one_of", "range"}:
        return "unknown"
    if req["role"] == "марка" and a.startswith("пугв") and b.startswith("пугвнг"):
        return "unknown"
    if req["role"] == "защита" and op == ">=" and len(a) == len(b) == 2:
        return (
            "satisfied"
            if all(left <= right for left, right in zip(a, b, strict=True))
            else "conflict"
        )
    if op == "one_of" or got["operator"] == "one_of":
        if op not in {"one_of", "="} or got["operator"] == "range":
            return "unknown"
        return "satisfied" if set(a.split("|")) & set(b.split("|")) else "conflict"
    try:
        x, y = [Decimal(v) for v in a.split("|")], [Decimal(v) for v in b.split("|")]
    except ArithmeticError:
        return "conflict"
    if op == "range":
        if got["operator"] == "range":
            ok = min(y) <= min(x) and max(y) >= max(x)
        else:
            ok = min(x) <= y[0] <= max(x)
            if ok and req["role"] in {"температура", "напряжение входа"}:
                return "unknown"
    elif got["operator"] == "range":
        if op != "=":
            return "unknown"
        ok = min(y) <= x[0] <= max(y)
    else:
        ok = {
            "=": y[0] == x[0],
            ">=": y[0] >= x[0],
            "<=": y[0] <= x[0],
            ">": y[0] > x[0],
            "<": y[0] < x[0],
        }.get(op, False)
    return "satisfied" if ok else "conflict"


def compare_facts(required, offered):
    checks = []
    for req in required:
        values = [
            f for f in offered if f["role"] == req["role"] and f.get("scope") == req.get("scope")
        ]
        states = {satisfies(req, v) for v in values}
        if req["role"].endswith(" цепи"):
            result = "not_applicable"
        elif not values or "unknown" in states or ("conflict" in states and len(states) > 1):
            result = "unknown"
        else:
            result = "equal" if "equal" in states else next(iter(states))
        checks.append(dict(requirement=req, offered=values, result=result))
    return checks
