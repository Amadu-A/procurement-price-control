# app/infrastructure/sources/ridan/special_heat.py
"""Рублёвая РРЦ кабельных систем. Размер изделия не задаёт базис цены."""

import re
from decimal import Decimal

from .special_common import Record, amount, fact


def _properties(name: str, group: str, source: str) -> tuple[str | None, list[Record]]:
    params = []
    if " ДЛЯ " in group:
        params.append(
            fact("Назначение", group.partition(" ДЛЯ ")[2].lower(), None, source + " (группа)")
        )
    for title, pattern, unit in (
        ("Напряжение", r"\b(\d+)\s*В\b", "В"),
        ("Мощность", r"\b(\d+(?:[,.]\d+)?)\s*Вт\b(?!\s*/)", "Вт"),
        ("Ток", r"\b(\d+(?:[,.]\d+)?)\s*А\b", "А"),
        ("Площадь", r"\b(\d+(?:[,.]\d+)?)\s*м[²2]", "м²"),
        ("Длина", r"\b((?:менее |до )?\d+(?:[,.]\d+)?)\s*м\b", "м"),
        ("Линейная мощность", r"\b(\d+(?:[,.]\d+)?)\s*Вт\s*/\s*м\b", "Вт/м"),
        ("Удельная мощность", r"\b(\d+(?:[,.]\d+)?)\s*Вт\s*/\s*м[²2]", "Вт/м²"),
        ("Цвет", r"\b((?:бел|ч[ёе]рн|сер|графитов)(?:ый|ая)(?: матовый)?)", None),
        ("Исполнение", r"\b(отрезной|с вилкой|на шину DIN|встраиваемый|накладной|с Wi-Fi)\b", None),
        ("Сопротивление", r"\b(\d+(?:[,.]\d+)?)\s*кОм\b", "кОм"),
        ("Степень защиты", r"\b(IP\d+(?:/IP\d+)?)\b", None),
        ("Датчик", r"\b(с (?:датчиком|комбинацией датчиков)[^,]*)", None),
        ("Размеры", r"\b(\d+[xх×]\d+[xх×]\d+)\s*мм\b", "мм"),
        ("Серия кабеля", r"\(([ВТС])\)", None),
        (
            "Материал",
            r"\b(оцинк\. сталь|нерж\. сталь|медь|медная|нержавеющая|оцинкованная)\b",
            None,
        ),
        ("Количество в упаковке", r"\((\d+) шт\.\)", "шт"),
        ("Назначение", r"\bдля ([^,(]+)", None),
    ):
        for match in re.finditer(pattern, name, flags=re.I):
            params.append(fact(title, match[1], unit, source))
    values = {p["name"]: p["value"] for p in params}
    for size, title, unit in (
        ("Площадь", "Удельная мощность", "Вт/м²"),
        ("Длина", "Линейная мощность", "Вт/м"),
    ):
        if title in values or not name.startswith(("Мат нагревательный", "Кабель")):
            continue
        if (power := amount(values.get("Мощность"))) and (length := amount(values.get(size))):
            value = Decimal(power) / Decimal(length)
            params.append(
                fact(
                    title,
                    format(value.quantize(Decimal("0.001")).normalize(), "f"),
                    unit,
                    source,
                    derived=f"Мощность / {size.lower()}",
                    comparable=False,
                )
            )
    model = re.search(
        r"(?:Ridan |Терморегулятор |Roof clip )(?!Ridan )([A-Z][A-Za-z0-9-]+(?: [A-Za-z]+-\d+)?|[ML] BOX)",
        name,
    )
    return model[1] if model else None, params


def floor_row(values: list[str], group: str, page: int, line: int, raw: Record) -> Record:
    code, name, price = values
    request = price.lower() == "по запросу"
    if request and code.lower() == "спец. код":
        code = None
    gross = amount(price)
    if not name or not group or not request and not (gross and code):
        raise ValueError(f"Стр. {page} — неполная строка РРЦ")
    model, params = _properties(name, group, f"стр. {page}, строка {line}")
    if not params and request:
        params.append(fact("Назначение", group, None, f"стр. {page} (группа)"))
    raw["tariff"] = "РРЦ RUB с НДС"
    if "КАБЕЛИ НАГРЕВАТЕЛЬНЫЕ" in group or name.lower().startswith("кабель "):
        raw["review"] = "Единица цены кабеля не указана. Ориентир без пересчёта по длине"
        raw["unknown_basis"] = True
    if request:
        raw["reason"] = "По запросу"
    return {
        "code": code,
        "page": page,
        "row": line,
        "name": name,
        "original": name,
        "model": model,
        "group": group,
        "params": params,
        "gross": gross,
        "rub": gross,
        "currency": "RUB",
        "unit": None,
        "pack": next((p["value"] for p in params if p["name"] == "Количество в упаковке"), None),
        "status": "on_request" if request else "numeric",
        "raw": raw,
    }
