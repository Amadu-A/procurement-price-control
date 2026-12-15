# app/domain/kpsr_request.py
"""Разбор составных требований к арматуре для общего поиска и проверки предложения."""

import re
from decimal import Decimal

from app.domain.characteristics import decimal_text
from app.domain.kpsr import (
    KV,
    MAKER,
    MATERIAL,
    MODEL,
    NUMBER,
    PATTERNS,
    TEMP,
    characteristic,
    marking,
)

FAMILY = re.compile(r"\b(КПСР|КССР|РА(?=-[АВРМ(]))\b", re.I)


def requested_mark(text):
    """Фрагмент условного обозначения без названия и примечаний заявки."""
    for family, pattern in PATTERNS.items():
        if match := pattern.search(text):
            return family, match[0]
    return None


def filters(text):
    """Явные параметры можно искать вместе или по отдельности."""
    values = []
    if complete := requested_mark(text):
        family, stamp = complete
        _, facts = marking(family, stamp)
        values.extend(facts.items())
        text = text.replace(stamp, " ")
    elif m := re.search(
        r"\bКПСР\s+([12]\.[12][127])(?:-(\d+))?(?:-(?:[ХX]{2}|" + NUMBER + r")-([12]\.\d{4}|0))?",
        text,
        re.I,
    ):
        values.append(("Модельное исполнение", m[1]))
        if m[2]:
            values.append(("Условный проход", m[2]))
        if m[3]:
            values.append(("Код привода", m[3]))
    for pattern, label in (
        (r"\b(?:DN|Ду)\s*(\d{1,6})\b", "Условный проход"),
        (r"\b(?:PN|Ру)\s*(\d{1,6})\b", "Номинальное давление"),
        (r"\bсери[ия]\s*(\d{3})\b", "Серия"),
        (r"\b([12]\.\d{4})\b", "Код привода"),
        (r"\b(24|220|230)\s*[ВV]\b", "Напряжение питания"),
        (r"\b(\d{2,3})\s*°\s*[CС]\b", TEMP),
        (r"\b(1[.,]6|2[.,]5|4(?:[.,]0)?)\s*МПа\b", "Рабочее давление"),
        (r"\b(?:Кв|Kv)[уy]?\s*(" + NUMBER + r")\b", KV),
        (r"\b(REGADA|DAV|Катрабел|HW|ПЭК)\b", MAKER),
        (r"\b(ST\s*(?:mini|0\.1|[012])|DAV-\d+(?: ФБ)?|TW-\d+|МИМ\s*\d+|HW\.1500)\b", MODEL),
        (r"\b(1F)\b", "Код запорности"),
        (r"\b(IV|[АA]/VI)\b", "Класс герметичности"),
        (r"\b(У\d{1,8}(?:[.,]\d{1,6})?)\b", "Климатическое исполнение"),
    ):
        for match in re.finditer(pattern, text, re.I):
            value = match[1]
            if label == MAKER:
                value = "Катрабел" if value.lower() == "катрабел" else value.upper()
            elif label == MODEL:
                value = re.sub(r"^(ST|МИМ)\s*", r"\1 ", value.upper()).replace("MINI", "mini")
            elif label in (KV, "Рабочее давление"):
                value = decimal_text(Decimal(value.replace(",", ".")))
            else:
                value = value.upper().replace("A/VI", "А/VI")
            values.append((label, value))
    if m := re.search(r"\b(СЧ|СТ|НЖ|ВЧ)\b", text, re.I):
        values.append(("Материал корпуса", MATERIAL[m[1].upper()]))
    if re.search(r"\bразделительн", text, re.I):
        values.append(("Тип клапана", "Разделительный"))
    if re.search(r"\bсмесительн", text, re.I):
        values.append(("Тип клапана", "Смесительный"))
    if re.search(r"\b(?:с|без)\s+ручн\w*\s+дубл[ёе]р", text, re.I):
        values.append(
            (
                "Ручной дублёр",
                "Без ручного дублёра" if "без" in text.lower() else "С ручным дублёром",
            )
        )
    for material in sorted(MATERIAL.values(), key=len, reverse=True):
        if material.lower() in text.lower():
            values.append(("Материал корпуса", material))
            break
    if re.search(r"\bпод привод\b", text, re.I):
        values.append(("Код привода", "0"))
    for pattern, mode in (
        (r"тр[её]х(?:позицион|точ)", "Трёхпозиционное"),
        ("аналогов", "Аналоговое"),
    ):
        if re.search(pattern, text, re.I):
            values.append(("Тип управления", mode))
    return list(dict.fromkeys(values))[:24]


def request(row):
    """Грамматика полного обозначения или параметрического запроса с явным семейством."""
    text = " ".join(row.get(k) or "" for k in ("name", "article", "note"))
    match = FAMILY.search(text)
    if not match:
        return None
    family = match[1].upper()
    if row.get("article") and not requested_mark(row["article"]):
        return None
    values = filters(text)
    if not values:
        return None
    values.append(("Тип изделия", "Регулятор" if family == "РА" else "Клапан"))
    return family, [
        dict(characteristic(k, v), origin="rule", evidence=text.strip()) for k, v in values
    ]


def core(family):
    if family == "ра":
        return {"type", "dn", "pn", "Материал корпуса", TEMP}
    if family in ("кпср", "ксср"):
        return {"type", "dn", "pn", "Код привода", "Материал корпуса", TEMP}
    return set()
