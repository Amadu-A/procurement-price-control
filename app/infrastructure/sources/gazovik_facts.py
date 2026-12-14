# app/infrastructure/sources/gazovik_facts.py
"""Смысл характеристик в именованных колонках газового оборудования."""

import re
from datetime import date, datetime

from openpyxl.utils.datetime import to_excel

from app.infrastructure.sources.matrix_book import flat

# Ключи сопоставляют заголовки таблицы с названиями параметров общего каталога.
FIELDS = {
    "dn": ("Условный проход", None),
    "size": ("Диаметр прохода", "мм"),
    "pn": ("Номинальное давление", "бар"),
    "pn_kg": ("Номинальное давление", "кгс/см²"),
    "pressure_kg": ("Рабочее давление", "кгс/см²"),
    "in": ("Максимальное входное давление", "МПа"),
    "out": ("Выходное давление", "кПа"),
    "pmax": ("Максимальное рабочее давление", "МПа"),
    "setting": ("Диапазон настройки", "кПа"),
    "out_mb": ("Выходное давление", "мбар"),
    "reg_in": ("Настройка входного давления", "кПа"),
    "upper": ("Настройка ПЗК по превышению", "кПа"),
    "lower": ("Настройка ПЗК по понижению", "кПа"),
    "relief": ("Настройка сбросного клапана", "кПа"),
    "relief_mb": ("Диапазон срабатывания ПСК", "мбар"),
    "trip_mb": ("Диапазон срабатывания ПЗК", "мбар"),
    "flow": ("Максимальный расход", "м³/ч"),
    "flow_n": ("Максимальный расход газа при нормальных условиях", "Нм³/ч"),
    "capacity_n": ("Диапазон пропускной способности", "Нм³/ч"),
    "regulator": ("Тип регулятора", None),
    "mount": ("Монтаж оборудования", None),
    "kit": ("Варианты комплектации", None),
    "meter": ("Тип счётчика", None),
    "heat_kw": ("Номинальная теплопроизводительность", "кВт/ч"),
    "heat_cal": ("Номинальная теплопроизводительность по калорийности", "Мкал/ч"),
    "volume": ("Отапливаемый объём", "тыс. м³"),
    "days": ("Срок изготовления", "дн."),
    "conn": ("Тип присоединения", None),
    "voltage": ("Напряжение питания", None),
    "sphere": ("Сферическая зона", None),
    "desc": ("Краткие характеристики", None),
    "passage": ("Тип прохода", None),
    "sensor": ("Тип датчика", None),
    "compatible": ("Совместимые клапаны", None),
    "power": ("Мощность", "Вт"),
}


def read_fields(grid, row, spec, diagnostics):
    params = {}
    for entry in spec.split():
        col, key = entry.split(":")
        cell = grid.cell(row, col)
        if cell is None:
            continue
        label, unit = FIELDS[key]
        raw = cell.value
        if isinstance(raw, (date, datetime)):
            if key == "size" and grid.title == "ALSO" and cell.number_format.lower() == "d/m":
                diagnostics.append(
                    f"{cell.coordinate}: размер {raw.day}/{raw.month}, число Excel {to_excel(raw):g}, маска d/m"
                )
                raw = f"{raw.day}/{raw.month}"
            else:
                diagnostics.append(
                    f"{cell.coordinate}: дата в техническом поле, значение требует проверки"
                )
                continue
        val = flat(raw)
        if re.fullmatch(r"[+-]?\d+\.0+", val):
            val = val.split(".")[0]
        if key == "dn" and "корпус" in val.lower():
            label = "Тип корпуса"
        elif key == "dn" and not val.isdecimal():
            label = "Варианты условного прохода"
        elif key == "in" and "/" in val:
            label = "Варианты входного давления"
        elif key == "pressure_kg" and "/" in val:
            label = "Варианты рабочего давления"
        if val and val.strip("-—–* "):
            if key in ("flow_n", "reg_in", "upper", "lower", "relief", "setting") and re.search(
                r"[¹²³*]+$", val
            ):
                params["Сноска · " + label] = (re.search(r"([¹²³*]+)$", val)[1], None)
                val = val.rstrip("¹²³*")
            params[label] = (val, unit)
    return params


def described(text, params):
    patterns = (
        ("Условный проход", r"\b(?:Д[уУ]|DN)\s*=?\s*(\d+(?:\s*[,/]\s*\d+)*)", None),
        ("Максимальный расход", r"Qmax\s*=\s*([\d.,; …]+)\s*м[3³]", "м³/ч"),
        ("Степень защиты", r"\b(IP[- ]?\d{2})", None),
        ("Напряжение питания", r"\b(\d+(?:\s*/\s*\d+)?)\s*В\b", "В"),
        ("Давление", r"Pmax\s*=\s*([\d.,]+)\s*МПа", "МПа"),
        ("Тонкость фильтрации", r"(?:d|δ)\s*=\s*(\d+)\s*мкм", "мкм"),
        (
            "Межосевое расстояние",
            r"(?:межосевое расстояние|межосевое|L)\s*[=:]?\s*(\d+)\s*мм",
            "мм",
        ),
        ("Контроллер", r"\b(ЕК270|ТС220|Миконт-186|БВР, М)\b", None),
        ("Маркировка взрывозащиты", r"\b(Ex[a-z0-9]+)\b", None),
    )
    for label, regex, unit in patterns:
        if label not in params and (m := re.search(regex, text, re.I)):
            value = m[1].strip()
            if label == "Условный проход" and not value.isdecimal():
                label = "Варианты условного прохода"
            if label == "Степень защиты":
                value = value.replace("-", "").replace(" ", "").upper()
            params[label] = (value, unit)
    lower = text.casefold().replace("ё", "е")
    gases = []
    if re.search(r"метан|прир(?:одный|\.)\s*газ|[сc][нh]4", lower):
        gases.append("CH4")
    if re.search(r"оксид углерода|угарн|\b[сc][оo]\b", lower):
        gases.append("CO")
    if gases:
        params["Контролируемый газ"] = (" + ".join(gases), None)
    for label, pattern in (
        (
            "Расположение датчика температуры",
            r"(?:монтаж )?датчика температур[ыа-я ]+?(на корпус[а-я]*|в патрубке|в патрубок)",
        ),
        ("Направление потока", r"(левый/правый|л-пр,\s*пр-л|слева направо|справа налево)"),
        ("Число порогов срабатывания", r"(двумя порогами|2-мя порогами|одним порогом)"),
        ("Наличие клапана", r"(без клапана|с клапаном)"),
        ("Климатическое исполнение", r"(УХЛ\d+(?:\.\d+)?|У[З3]\.\d+)"),
    ):
        if m := re.search(pattern, text, re.I):
            params[label] = (m[1], None)
    interfaces = re.findall(r"\b(?:GSM(?:/GPRS)?|Wi-Fi|RS[- ]?(?:232|485)|USB|GPRS)\b", text, re.I)
    if interfaces:
        params["Интерфейсы"] = (", ".join(dict.fromkeys(interfaces)), None)


def variant_facts(variant, params):
    lower = variant.lower()
    for label, choices in (
        (
            "Материал корпуса",
            (
                ("алюмини", "алюминий"),
                ("сталь, чугун", "сталь / чугун"),
                ("сталь", "сталь"),
                ("стальном", "сталь"),
            ),
        ),
        (
            "Тип присоединения",
            (
                ("межфланц", "межфланцевое"),
                ("фланц", "фланцевое"),
                ("муфт", "муфтовое"),
                ("приварк", "приварное"),
                ("резьб", "резьбовое"),
            ),
        ),
        (
            "Исполнение по взрывозащите",
            (("взрывозащищ", "взрывозащищённое"), ("общепромышлен", "общепромышленное")),
        ),
        ("Регулятор расхода", (("без регулятора расхода", "нет"), ("с регулятором расхода", "да"))),
        (
            "Нормальное положение",
            (
                ("нормально откры", "нормально открытое"),
                ("нормально закры", "нормально закрытое"),
                ("нормально-откры", "нормально открытое"),
            ),
        ),
        (
            "Внутренняя вставка",
            (("без внутренней вставки", "нет"), ("с внутренней вставкой", "да")),
        ),
    ):
        if match := next((value for token, value in choices if token in lower), None):
            params[label] = (match, None)
    if m := re.search(r"ход (\d+) \((±\d+)\)", variant, re.I):
        params["Осевой ход"] = (m[1], "мм")
        params["Перемещение"] = (m[2], "мм")
    if m := re.fullmatch(r"До ([\d,]+) м", variant, re.I):
        params["Максимальная длина исполнения"] = (m[1], "м")
    if m := re.search(r"Pmax ([\d.,]+) МПа", variant, re.I):
        params["Максимальное рабочее давление"] = (m[1], "МПа")
