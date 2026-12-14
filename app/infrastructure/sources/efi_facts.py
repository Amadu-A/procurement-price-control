# app/infrastructure/sources/efi_facts.py
"""Подтверждённые технические параметры из колонок и групповых подписей ЭФИ."""

import re
from decimal import Decimal

from app.infrastructure.sources.matrix_book import flat

DN = "Условный проход"
PN = "Номинальное давление"
KVS = "Пропускная способность Kvs"
CONN = "Тип присоединения"
BODY = "Материал корпуса"
VOLT = "Напряжение питания"
VALVE_COLS = {"B": CONN, "C": DN, "D": KVS, "E": "Модификация"}
KIT_COLS = dict(
    zip(
        "BCDEFGHI",
        (
            "Исполнение",
            CONN,
            DN,
            KVS,
            "Конструкция",
            VOLT,
            "Сигнал управления",
            "Сигнал обратной связи",
        ),
        strict=True,
    )
)
REG_COLS = dict(
    zip("BCDEFG", (BODY, CONN, DN, KVS, "Диапазон регулирования", "Цвет пружины"), strict=True)
)
PART_COLS = dict(zip("BCDEFG", ("Серия", "Исполнение", CONN, DN, KVS, "Конструкция"), strict=True))
DRIVE_COLS = {"F": VOLT, "G": "Сигнал управления", "H": "Ход штока", "I": "Усилие привода"}


def put(params, label, value, unit=None):
    s = flat(value)
    if s and s not in ("—", "-"):
        if label == DN and "/" in s:
            label = "Варианты условного прохода"
        elif label == "Сигнал обратной связи" and "/" in s:
            label = "Варианты сигналов обратной связи"
        params[label] = (s, unit)


def columns(grid, row, mapping, params):
    for col, label in mapping.items():
        value = grid.text(row, col)
        unit = {KVS: "м³/ч", "Диапазон регулирования": "МПа"}.get(label)
        if label == KVS:
            value = re.sub(r"\s*м[³3]/ч.*$", "", value, flags=re.I)
        if label == VOLT and re.fullmatch(r"[\d.,]+", value):
            unit = "В"
        if label in ("Ход штока", "Усилие привода"):
            pattern, unit = (r"\s*мм$", "мм") if label == "Ход штока" else (r"\s*Н$", "Н")
            value = re.sub(pattern, "", value, flags=re.I).replace(" ", "")
        put(params, label, value, unit)


def parse_text(text, facts):
    patterns = (
        (DN, r"(?:\bDN|Ду)\s*(\d+(?:/\d+)?)", None),
        (
            BODY,
            r"(?:материал\s+(?:корпуса\s*)?[-–:]\s*|корпус\s+)(чугун|латунь|сталь|серый чугун|высокопрочный чугун)",
            None,
        ),
        ("Минимальная температура", r"[TТ]min\s*=\s*([+\-−]?\d+)", "°C"),
        ("Максимальная температура", r"[TТ](?:max|макс)\s*[=:]\s*([+\-−]?\d+)", "°C"),
        (
            "Диапазон настройки перепада давления",
            r"диапазон настройки\s*([\d.,]+\s*[-–]\s*[\d.,]+)\s*кПа",
            "кПа",
        ),
        (
            "Диапазон настройки температуры",
            r"диапазон настройки\s*([\d.,]+\s*[-–]\s*[\d.,]+)\s*°C",
            "°C",
        ),
        ("Модель привода", r"\+\s*электропривод\s+(.+?)(?:\s*\(|\s+с функцией|$)", None),
        ("Усилие привода", r"приводное усилие\s*(\d+)\s*Н", "Н"),
        (KVS, r"\bKvs\s*=\s*([\d.,]+)", "м³/ч"),
        ("Серия", r"(?:\bсерия\s+(\d+)|\b([A-Za-z]+\.[Bb][Yy](?:-\dL?)?|T-3020)\b)", None),
        (
            "Резьба",
            r"(?:резьба(?: присоединительных муфт)?\s*[:–-]?\s*|присоединение\s*[-–]\s*)([RGMМ][^,;]*?(?:,\d+)?)(?=,\s*[а-яА-Я]|\s+Резьба|;|$)",
            None,
        ),
        ("Цвет", r"цвет\s*[-–]\s*([^,.;]+)", None),
        ("Материал", r"Материалы\s*[-–]\s*(.+?)(?:;|$)", None),
        ("Таблица фигур", r"\b(?:т/ф\s*)?(\d{2}[Бб][\d]+[а-я]+\d*)\b", None),
        ("Длина", r"(?:[Ll]\s*=|длина|,\s*)\s*(\d+)\s*мм\b", "мм"),
        ("Исполнение", r"\b(исп\.\s*\d+)", None),
        ("Климатическое исполнение", r"\b(УХЛ\s*\d+(?:\.\d+)?)", None),
    )
    for label, pattern, unit in patterns:
        if match := re.search(pattern, text, re.I):
            put(facts, label, next(v for v in match.groups() if v is not None).strip(" ,"), unit)
    if m := re.search(r"[PР]N\s*(\d+(?:[.,]\d+)?)\s*(МПа)?", text, re.I):
        value = Decimal(m[1].replace(",", ".")) * (10 if m[2] else 1)
        put(facts, PN, format(value.normalize(), "f"))
    for label, feature, negative in (
        ("Измерительные ниппели", r"изм\.\s*ниппел", r"без изм\.\s*ниппел"),
        ("Дренаж", r"дренаж", r"без дренажа"),
        ("Штуцер импульсной трубки", r"штуцер.{0,38}импульс", r"без штуцера"),
        ("Покрытие", r"покрыти", r"без покрытия"),
        ("Переходник", r"переходник", r"без переходника"),
        ("Функция безопасности", r"с функцией безопасности", r"без функции безопасности"),
        ("Предварительная настройка", r"с пред\.\s*настройкой", r"без пред"),
    ):
        if re.search(feature, text, re.I):
            put(facts, label, "нет" if re.search(negative, text, re.I) else "да")


def attributes(facts):
    return [{"name": key, "value": val, "unit": unit} for key, (val, unit) in facts.items()]
