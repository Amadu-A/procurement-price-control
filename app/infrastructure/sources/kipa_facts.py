# app/infrastructure/sources/kipa_facts.py
"""Единое представление табличных характеристик КИПА в предложении и наименовании."""

import re

from app.infrastructure.sources.grandfar import Table
from app.infrastructure.sources.grandfar_facts import Characteristics, watts
from app.infrastructure.sources.matrix_book import Grid
from app.infrastructure.sources.pump_facts import equipment, speeds

CAPTIONS = {
    "Номинальная производительность": "ном. расход ",
    "Номинальный напор": "ном. напор ",
    "Максимальный расход": "макс. расход ",
    "Максимальный напор": "макс. напор ",
}


def _pump(model: str, series: str) -> Characteristics:
    facts = equipment("КИПА", model, series)
    if series in {"МНВ", "МНВН"}:
        facts.add("Тип насоса", "Центробежный")
        facts.add("Конструкция", "Многоступенчатый")
        facts.add("Ориентация", "Вертикальный")
    else:
        facts.add("Тип насоса", "Циркуляционный")
        if series == "ЦНК":
            facts.add("Тип ротора", "Мокрый")
        else:
            facts.add("Исполнение", "Линейный")
    return facts


def _read(facts: Characteristics, series: str, label: str, value: str, unit: str) -> str:
    if series == "ЦНК" and label in {"Мощность", "Максимальный расход", "Максимальный напор"}:
        speeds(facts, label, value, unit)
        amount = "/".join(mode[label]["value"] for mode in facts.modes)
    else:
        if label == "DN" and not re.fullmatch(r"DN\s*\d+", value, re.I):
            raise ValueError("ожидается условный проход DN")
        if label == "Материал проточной части":
            value = re.sub(r"^нерж\.\s*сталь$", "нержавеющая сталь", value, flags=re.I)
        facts.read(label, value, unit)
        if label == "DN":
            return facts.identity["size"]
        if label == "Напряжение питания":
            phase = facts.params[-1]
            prefix = ""
            if phase["name"] == "Количество фаз":
                if phase["value"] not in {"1", "3"}:
                    raise ValueError("ожидается одна или три фазы")
                prefix = phase["value"] + "×"
            return prefix + facts.identity["variant"]
        amount = facts.params[-1]["value"]
        if label == "Мощность":
            facts.extra["watts"] = watts(amount, unit)
        if label == "Частота вращения":
            facts.identity["execution"] = value
            return f"{amount} об/мин {facts.extra.get('rpm_suffix', '')}".strip()
        if label == "Материал проточной части":
            return amount
    return f"{CAPTIONS.get(label, '')}{amount.replace('.', ',')} {unit}"


def characteristics(
    grid: Grid, table: Table, row: int, model: str, series: str
) -> tuple[Characteristics, str, dict[str, str]]:
    facts = _pump(model, series)
    sources = {p["name"]: f"{grid.title}!C2" for p in facts.params}
    sources.update(
        {
            "Бренд": "КИПА",
            "Единица измерения": "Профиль КИПА",
            "Серия": f"{grid.title}!A2, {grid.title}!{table.model}{row}",
            "Модель": f"{grid.title}!{table.model}{row}",
        }
    )
    name = [grid.text(2, "C"), model]
    for label, (col, unit) in table.columns.items():
        cell = grid.val(row, col)
        value = format(cell, ".14g") if isinstance(cell, float) else grid.text(row, col)
        start = len(facts.params)
        try:
            name.append(_read(facts, series, label, value, unit))
        except ValueError as exc:
            raise ValueError(f"{col}{row}, {label}: {exc}") from exc
        for param in facts.params[start:]:
            sources[param["name"]] = f"{grid.title}!{grid.anchor(row, col)}"
    return facts, ", ".join(name), sources
