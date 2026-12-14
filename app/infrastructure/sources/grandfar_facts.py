# app/infrastructure/sources/grandfar_facts.py
"""Значения столбцов GRANDFAR. Единицы и нормализация принадлежат общему словарю."""

import re
from dataclasses import dataclass, field
from decimal import Decimal

from app.domain.characteristics import decimal_text, dictionary

SUPPLY = re.compile(r"(?:(\d)\s*[хx×]\s*)?(\d+)\s*В\s*/\s*(\d+)\s*Гц", re.I)
WINDINGS = re.compile(r"[△Δ]\s*([\d.,]+)(?:\s*/\s*Y\s*([\d.,]+))?")
ROTATION = re.compile(r"(\d+)\s*об/мин(?:\s*(\(\d+\)))?")
MODES = ("Мощность", "Ток", "Максимальный расход", "Максимальный напор")


def positive(value: str) -> str:
    text = value.strip().replace(",", ".")
    if not re.fullmatch(r"\d{1,12}(?:\.\d{0,16})?", text) or not Decimal(text):
        raise ValueError("ожидается положительное число")
    return decimal_text(Decimal(text))


def watts(value: str, unit: str) -> str:
    return decimal_text(Decimal(value) * dictionary().unit(unit)[2] / dictionary().unit("Вт")[2])


@dataclass
class Characteristics:
    """Независимые признаки одного изделия и связанные значения режимов в порядке книги."""

    params: list[dict] = field(default_factory=list)
    identity: dict[str, str] = field(default_factory=dict)
    modes: list[dict] = field(default_factory=list)
    extra: dict = field(default_factory=dict)

    def add(self, name: str, value: str, unit: str | None = None) -> None:
        self.params.append(dict(name=name, value=value, unit=unit))

    def connection(self, value: str, unit: str) -> None:
        if dn := re.fullmatch(r"DN\s*(\d+)", value, re.I):
            size = positive(dn[1])
            self.add("Условный проход", size, "мм")
            self.identity["size"] = "DN" + size
            return
        text = value.replace("″", '"').replace(",", ".")
        if '"' in text:
            unit = "дюйм"
            text = text.replace('"', "")
        parts = re.split("[xх×]", text)
        if len(parts) == 1 and re.fullmatch(r"G?\d+[½¼¾]?", text) and unit == "дюйм":
            name = (
                "Присоединительная резьба" if text.startswith("G") else "Присоединительный размер"
            )
            size = text
        elif len(parts) <= 2:
            name = "Присоединительный размер"
            size = "×".join(map(positive, parts))
        else:
            raise ValueError("не распознан размер присоединения")
        self.add(name, size, unit)
        self.identity["size"] = f"{size} {unit}"

    def supply(self, value: str) -> None:
        if not (match := SUPPLY.fullmatch(value)):
            raise ValueError("не распознано питание")
        phase, voltage, frequency = match.groups()
        self.add("Напряжение питания", voltage, "В")
        self.add("Частота питающей сети", frequency, "Гц")
        if phase:
            self.add("Количество фаз", phase, "шт")
        self.identity["variant"] = f"{voltage} В, {frequency} Гц"

    def power(self, value: str, unit: str) -> None:
        if unit == "Вт":
            value = value.removesuffix("W").removesuffix("Вт").strip()
        if re.search("[~–-]", value):
            low, high = (watts(positive(part), unit) for part in re.split("[~–-]", value))
            if Decimal(low) > Decimal(high):
                raise ValueError("перепутаны границы диапазона")
            self.add("Min мощность", low, "Вт")
            self.add("Максимальная мощность", high, "Вт")
            self.identity["configuration"] = f"{low}–{high} Вт"
        else:
            amount = positive(value)
            self.add("Мощность", amount, unit)
            self.identity["configuration"] = f"{watts(amount, unit)} Вт"

    def mode(self, name: str, value: str, unit: str) -> None:
        sequence = [positive(part) for part in re.split(r"\|\||/", value)]
        if len(sequence) != len(self.modes):
            raise ValueError("неполная последовательность для трёх скоростей")
        if name == "Мощность":
            sequence = [watts(v, unit) for v in sequence]
            unit = "Вт"
            self.identity["configuration"] = " / ".join(sequence) + " Вт"
        self.add(name + " по режимам", " / ".join(sequence), unit)
        for mode, amount in zip(self.modes, sequence, strict=True):
            mode[name] = dict(value=amount, unit=unit)

    def read(self, name: str, value: str, unit: str) -> None:
        if not value or value == "/":
            raise ValueError("нет значения")
        if name == "DN":
            self.connection(value, unit)
        elif name == "Напряжение питания":
            self.supply(value)
        elif self.modes and name in MODES:
            self.mode(name, value, unit)
        elif name == "Мощность":
            self.power(value, unit)
        elif name == "Ток":
            if match := WINDINGS.fullmatch(value):
                self.add("Ток при соединении треугольником", positive(match[1]), "А")
                if match[2]:
                    self.add("Ток при соединении звездой", positive(match[2]), "А")
            else:
                self.add(name, positive(value.rstrip("AА")), "А")
        elif name == "Частота вращения":
            if not (rpm := ROTATION.fullmatch(value)):
                raise ValueError("не распознана частота вращения")
            self.add(name, positive(rpm[1]), "об/мин")
            if rpm[2]:
                self.extra["rpm_suffix"] = rpm[2]
        elif name.startswith("Материал "):
            if not re.search("[а-яa-z]", value, re.I):
                raise ValueError("не распознан материал")
            material = re.sub(r"^нержав\.\s*сталь$", "нержавеющая сталь", value, flags=re.I)
            self.add(name, material)
            self.identity["execution"] = f"{name}: {material}"
        elif name == "Размер направляющих муфты":
            size = positive(value.rstrip('"″'))
            self.add(name, size, unit)
            self.identity["execution"] = f"направляющие {size}″"
        else:
            self.add(name, positive(value), unit)
