# app/domain/energy_request.py
"""Запрос конкретного комплекта Энерготехномаша с заданным приводом или без него."""

import re

from app.domain.characteristics import dictionary

BRAND = "Энерготехномаш"
FLOW = "Пропускная способность Kvs"


def request(row):
    text = " ".join((row.get(k) or "").strip() for k in ("name", "note", "brand")).strip()
    if BRAND.lower() not in text.lower() or "клапан" not in text.lower():
        return None
    dn = re.search(r"\b(?:Ду|DN)\s*(\d+)\b", text, re.I)
    drive = re.search(
        r"\b(LEA-\d+-\d(?:/\d| \(\d\))?|МИМ\s*\d+|VTM(?:-I)?\s+[\w.+/-]+|ST\s+(?:mini|0(?:\.1)?)\s+[\w./-]+)(?=\s|,|$)",
        text,
        re.I,
    )
    if not dn or not drive and not re.search(r"\bбез привода\b", text, re.I):
        return None
    if re.search(r"тр[её]хходов", text, re.I):
        kind = "Клапан трёхходовой"
    elif re.search("запорно", text, re.I):
        kind = "Клапан запорно-регулирующий"
    elif re.search("регулирующ", text, re.I):
        kind = "Клапан регулирующий"
    else:
        return None
    values = [
        ("Бренд", BRAND),
        ("Тип изделия", kind),
        ("Условный проход", dn[1]),
        ("Наличие привода", "да" if drive else "нет"),
    ]
    if drive:
        values.append(("Модель привода", re.sub(r"МИМ\s*", "МИМ ", drive[1], flags=re.I)))
    if m := re.search(
        r"\b(серый чугун|высокопрочный чугун|сталь\s+25Л|нержавеющая сталь|сталь|чугун)\b",
        text,
        re.I,
    ):
        values.append(("Материал корпуса", m[1]))
    if m := re.search(r"\b(вода/пар|пар|вода)\b", text, re.I):
        values.append(("Рабочая среда", m[1]))
    if m := re.search(r"(\d+)\s*°\s*[СC]\b", text, re.I):
        values.append(("Максимальная рабочая температура", m[1], "°C"))
    if m := re.search(r"\b(?:Ру|PN)\s*(\d+)\b", text, re.I):
        values.append(("Номинальное давление", m[1], "бар"))
    if m := re.search(r"\b[KК][vв][ysу]?\s*=?\s*(\d+(?:[.,]\d+)?)", text, re.I):
        values.append((FLOW, m[1], "м³/ч"))
    if m := re.search(r"\b(с|без) позиционер(?:ом|а)(?:\s+([\w-]+))?", text, re.I):
        values.append(("Наличие позиционера", "нет" if m[1].lower() == "без" else "да"))
        if m[2]:
            values.append(("Модель позиционера", m[2]))
    if m := re.search(r"\b(\d+)\s*[ВV]\b", text, re.I):
        values.append(("Напряжение питания", m[1], "В"))
    facts = []
    for args in values:
        fact, issue = dictionary().fact(*args)
        if issue:
            return None
        facts.append(dict(fact, origin="rule", evidence=text))
    return BRAND, facts
