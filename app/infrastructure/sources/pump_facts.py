# app/infrastructure/sources/pump_facts.py
"""Общие признаки насосов из явно указанных параметров. Цифры в коде модели не разбираются."""

import re
from dataclasses import replace
from decimal import Decimal

from app.domain.characteristics import decimal_text
from app.infrastructure.sources.grandfar_facts import Characteristics, positive
from app.infrastructure.sources.matrix_book import finish
from app.infrastructure.sources.santech.rules import dates

NUM = r"\d+(?:[.,]\d+)?"


def dated(rows, version, checkpoint, counts, issues, config):
    days = dates(config.get("original_filename") or "")
    day = next(iter(days)) if len(days) == 1 else None
    if day:
        counts.update(filename_date=day.isoformat(), date_source="filename")
    return replace(finish(rows, version, checkpoint, counts, issues), price_date=day)


def equipment(brand, model, series, kind="Насос", unit="шт"):
    facts = Characteristics()
    for name, value in (
        ("Бренд", brand),
        ("Модель", model),
        ("Серия", series),
        ("Тип изделия", kind),
        ("Единица измерения", unit),
    ):
        if value:
            facts.add(name, value)
    return facts


def speeds(facts, name, value, unit):
    if not facts.modes:
        facts.modes = [{}, {}, {}]
        facts.add("Количество скоростей", "3", "шт")
    facts.mode(name, value, unit)
    largest = max(Decimal(m[name]["value"]) for m in facts.modes)
    facts.add("Максимальная мощность" if name == "Мощность" else name, decimal_text(largest), unit)


def electric(facts, text, *, power=True):
    """Питание, частота и мощность. Возвращает начало суффикса с характеристиками."""
    positions = []

    def add(match, label, value, unit):
        positions.append(match.start())
        facts.add(label, value, unit)

    if power and (kw := re.search(rf"(?<![\d.,])({NUM})\s*(квт|kw|вт|w)\b", text, re.I)):
        unit = "кВт" if len(kw[2]) > 1 and kw[2].lower() != "вт" else "Вт"
        value = positive(kw[1])
        add(kw, "Мощность", value, unit)
        facts.identity["configuration"] = value + " " + unit
    hp = re.search(rf"\bHP\s*({NUM})|({NUM})\s*HP\b", text, re.I)
    if hp:
        positions.append(hp.start())
        facts.extra["horsepower"] = positive(hp[1] or hp[2])
        if power:
            facts.add("Мощность (л.с.)", facts.extra["horsepower"], "л.с.")
    pair = re.search(r"(?<!\d)(\d{3})/(\d{2})\s*(?:[ВV]\s*/\s*)?(?:Гц|Hz)", text, re.I)
    if not pair:
        pair = re.search(r"(?<!\d)(\d{3}/\d{3})-(\d{2})(?=\s|,|$)", text)
    voltage = re.search(
        r"(?<![\d.,])(?:([13])\s*[xх×]\s*)?(\d{3}(?:/\d{3})?)\s*(?:В|V(?:OLTS?)?)\b", text, re.I
    )
    freq = re.search(r"(?<!\d)(\d{2})\s*(?:Гц|Hz)\b", text, re.I)
    if voltage or pair:
        volts = voltage[2] if voltage else pair[1]
        add(voltage or pair, "Напряжение питания", volts, "В")
        facts.identity["variant"] = volts + " В"
    if freq or pair:
        add(freq or pair, "Частота питающей сети", freq[1] if freq else pair[2], "Гц")
    phase = re.search(r"\b(?:([13])\s*PHASE|TRIFAZE)\b", text, re.I)
    if phase:
        add(phase, "Количество фаз", phase[1] or "3", "шт")
    elif voltage and voltage[1]:
        facts.add("Количество фаз", voltage[1], "шт")
    rpm = re.search(r"(?<!\d)(\d{3,4})\s*(?:d/d|об/мин|rpm)\b", text, re.I)
    if rpm:
        add(rpm, "Частота вращения", rpm[1], "об/мин")
        facts.identity["execution"] = rpm[1] + " об/мин"
    return min(positions, default=len(text))
