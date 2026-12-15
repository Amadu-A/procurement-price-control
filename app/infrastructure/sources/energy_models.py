# app/infrastructure/sources/energy_models.py
"""Исполнения регуляторов и клапанов из шапки и области объединения ячеек."""

import re

from app.application.source_ports import SourceFormatError
from app.domain.characteristics import decimal_text
from app.infrastructure.sources.matrix_book import decimal

BRAND = "Энерготехномаш"
ITEM = "Тип изделия"
SERIES = "Серия"
DN = "Условный проход"
TEMP = "Максимальная рабочая температура"
PN = "Номинальное давление"
BODY = "Материал корпуса"
DRIVE = "Модель привода"
MEDIA = "Рабочая среда"
COMBINED = "Клапан регулирующий / запорно-регулирующий"


def housing(material, temperature, pn=None):
    match = re.search(r"до\s*(\d+)\s*°?\s*[CcСс]", temperature)
    if not match or not material:
        raise SourceFormatError("Не определена рабочая температура или материал корпуса")
    facts = {BODY: material, TEMP: (match[1], "°C")}
    if "25Л" in material:
        facts["Марка стали"] = "25Л"
    if "СЧ25" in material:
        facts["Марка материала"] = "СЧ25"
    if pn:
        facts[PN] = (decimal_text(decimal(pn, "Давление") * 10), "бар")
    return facts


def motor(model, text):
    if model == "Клапан":
        return {"Наличие привода": "нет"}
    info = text.lower().replace("ё", "е")
    facts = {DRIVE: model, "Наличие привода": "да", "Тип привода": "ЭИМ"}
    if "комбинирован" in info:
        facts["Тип управления"] = "трёхпозиционное и аналоговое"
    elif "трехпозицион" in info:
        facts["Тип управления"] = "трёхпозиционное"
    elif "аналогов" in info:
        facts["Тип управления"] = "аналоговое"
    if v := re.search(r"(\d+)\s*В\b", text):
        facts["Напряжение питания"] = (v[1], "В")
    if ip := re.search(r"IP\d\d", text):
        facts["Степень защиты"] = ip[0]
    if "датчик" in info:
        facts["Датчик положения"] = "нет" if "без датчика" in info else "да"
    if "4-20ма" in info:
        facts["Входной сигнал управления"] = ("4–20", "мА")
    if "концевыми" in info:
        facts["Наличие концевых выключателей"] = "да"
    if "функцией безопасности" in info:
        facts["Функция безопасности"] = "да"
    return facts


def simple(title, model):
    series = model.split("-")[0].split()[0]
    facts = {SERIES: series, "Модель": model}
    if title == "Датчики":
        kind = "Датчик или реле давления"
    elif model.startswith("КРП"):
        kind = "Клапан питания котлов"
        if m := re.search(r"Ду\s*(\d+)", model):
            facts[DN] = m[1]
    elif model.startswith("РД-3М"):
        kind = "Регулятор давления"
    else:
        kind = "Оборудование автоматики"
    return {ITEM: kind, **facts}


def regulators(g, n, model):
    core = housing(g.text(n, "C"), g.text(n, "E"), g.text(n, "D"))
    for entry in g.text(n, "B").split(";"):
        mode = entry.strip()
        if not re.fullmatch("Н[ОЗ]-РП?Д", mode):
            raise SourceFormatError(f"Исполнение УРРД {mode} не распознано")
        delta = mode.endswith("РПД")
        for pair in model.split(";"):
            bounds = pair.split("-")
            if len(bounds) != 2:
                raise SourceFormatError("Не определены границы настройки")
            a, b = (decimal(x, "Настройка") for x in bounds)
            if a >= b:
                raise SourceFormatError("Неверный диапазон настройки")
            yield {
                **core,
                ITEM: "Регулятор перепада давления" if delta else "Регулятор давления",
                SERIES: "УРРД",
                "Исполнение": mode,
                "Нормальное положение": "нормально открытое"
                if mode.startswith("НО")
                else "нормально закрытое",
                "Минимальное давление настройки": (decimal_text(a), "МПа"),
                "Максимальное давление настройки": (decimal_text(b), "МПа"),
                "Количество импульсных трубок": "2" if delta else "1",
                "Комплект поставки": "Импульсные трубки входят в комплект, манометры и штуцеры отдельно",
            }


def variants(g, n, model, family):
    if family == "УРРД":
        yield from regulators(g, n, model)
    elif family == "РТПД":
        yield {
            **housing(g.text(n, "B"), g.text(n, "D"), g.text(n, "C")),
            ITEM: "Регулятор температуры прямого действия",
            SERIES: family,
            "Термосистема": model,
        }
    elif family == "МИМ":
        drive, _, pos = model.partition(" с позиционером ")
        yield {
            **housing(g.text(n, "A"), g.text(n, "C"), g.text(n, "B")),
            SERIES: "РК/ЗРК",
            ITEM: COMBINED,
            MEDIA: "пар" if "пар" in g.title.lower() else None,
            DRIVE: drive,
            "Тип привода": "МИМ",
            "Наличие привода": "да",
            "Наличие позиционера": "да" if pos else "нет",
            "Модель позиционера": pos,
        }
    elif family == "ЭИМ":
        material, _, description = g.text(4, "A").partition(",")
        medium = description.partition("до")[0].strip()
        series = g.title.split()[0].replace("-", "/")
        kind = {"ТРК": "Клапан трёхходовой", "РК": "Клапан регулирующий", "РК/ЗРК": COMBINED}[
            series
        ]
        yield {
            **housing(material, description),
            SERIES: series,
            ITEM: kind,
            MEDIA: medium,
            **motor(model, g.text(n, "A")),
        }
    else:
        yield simple(g.title, model)


def designation(facts):
    if "Модель" in facts:
        return f"{facts[ITEM]} {BRAND} {facts['Модель']}"
    keys = (
        facts[ITEM],
        BRAND,
        facts[SERIES],
        facts.get("Исполнение"),
        facts.get("Термосистема"),
        "Ду" + facts[DN],
        "PN" + facts[PN][0] if PN in facts else "",
        facts[BODY],
        facts.get(MEDIA),
        "до " + facts[TEMP][0] + " °C",
    )
    parts = [" ".join(x for x in keys if x)]
    if "Исполнение" in facts:
        parts.append(
            f"{facts['Минимальное давление настройки'][0]}–{facts['Максимальное давление настройки'][0]} МПа"
        )
    if DRIVE in facts:
        parts.append("с приводом " + facts[DRIVE])
    if facts.get("Наличие привода") == "нет":
        parts.append("без привода")
    if pos := facts.get("Модель позиционера"):
        parts.append("с позиционером " + pos)
    return ", ".join(parts)
