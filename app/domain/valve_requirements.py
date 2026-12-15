# app/domain/valve_requirements.py
"""Явные требования к исполнению арматуры в строке спецификации."""

import re
from functools import lru_cache

from app.domain.characteristics import dictionary

FLANGE = re.compile(r"фланц[а-я]*\s*(?:на\s*)?(?:PN|Ру)\s*(\d+)", re.I)
LIMIT = "Максимальное рабочее давление"
EQUIPMENT = re.compile(
    r"\b(?:кран|затвор|задвижк\w*|вентиль|клапан|фильтр|компенсатор|рашворк|rushwork)\b", re.I
)
WORKING = re.compile(
    r"(?:(?:макс(?:имальное)?\.?)\s+)?рабочее\s+давление\s*[:=]?\s*(\d+(?:[.,]\d+)?)\s*(бар|МПа|кПа)\b",
    re.I,
)


@lru_cache(maxsize=2048)
def requirements(text: str, context: str):
    """Давление фланцев, рабочий предел и PN изделия проверяются независимо."""
    if not EQUIPMENT.search(context):
        return ()
    result = []
    d = dictionary()

    def add(name, value, fragment, unit=None):
        fact, issue = d.fact(name, value, unit)
        if not issue:
            result.append((fact, fragment))

    for m in FLANGE.finditer(text):
        add("Номинальное давление фланцев", m[1], m[0])
    for m in WORKING.finditer(text):
        add(LIMIT, m[1], m[0], {"бар": "бар", "мпа": "МПа", "кпа": "кПа"}[m[2].casefold()])
    if re.search(r"\b(?:затвор|задвижк\w*)\b", context, re.I):
        for pattern, name, value in (
            (r"\bпод\s+привод\b", "Исполнение под привод", "Да"),
            (r"\b(?:с\s+)?редуктор(?:ом)?\b", "Тип управления", "редуктор"),
            (r"\bштурвал(?:ом)?\b", "Тип управления", "штурвал"),
            (r"\b(?:электропривод|эл\.\s*привод)(?:ом)?\b", "Тип управления", "электропривод"),
        ):
            if m := re.search(pattern, text, re.I):
                add(name, value, m[0])
        for m in re.finditer(r"\b(\d+)\s*[ВV]\b", text, re.I):
            add("Напряжение питания", m[1], m[0], "В")
    return tuple(result)


def requested(row):
    return [pair for k in ("name", "note") for pair in requirements(row.get(k) or "", row["name"])]
