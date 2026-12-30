# app/infrastructure/sources/ridan/thermal_facts.py
"""Заголовки, модели, исполнения и применимость параметров RP.HE."""

import re

from .special_common import fact

_DN = re.compile(r"\(DN\s*(\d+)(?:\s*[-–—]\s*(\d+))?\)", re.I)
_MATERIAL = re.compile(
    r"\bматериал( корпуса)?\s*[=:–—-]\s*(?:корпус(, диск)?\s*—\s*)?([^;.,]+)", re.I
)
_UNITS = re.compile(
    r",\s*(°[СC]|℃|оС|кВт|Вт|бар|Па|мм|м|м2|дюймы|кг\.?|Н|Нм|А|В|с|м3/ча?с?|мм/c|ppm|%)$"
)
_MODEL = re.compile(r"^(?:Тип(?:\d+\))?|Модель)$", re.I)
_RENAMES = {
    "dn": "Условный проход",
    "pn": "Номинальное давление",
    "диапазон настройки температуры": "Диапазон регулирования температуры",
    "диапазон изм температур": "Диапазон измерения температуры",
    "диапазон изм. температур": "Диапазон измерения температуры",
    "кол-во пластин": "Количество пластин",
    "площадь одной пластины": "Площадь пластины",
    "площадь теплообмена, макс.": "Максимальная площадь теплообмена",
    "тмакс.": "Максимальная температура",
}
_UNIT_NAMES = {
    "°С": "°C",
    "℃": "°C",
    "оС": "°C",
    "м3/ч": "м³/ч",
    "м3/час": "м³/ч",
    "м2": "м²",
    "дюймы": "дюйм",
    "кг.": "кг",
    "мм/c": "мм/с",
}


def _scope(text: str, dn: str | None) -> str:
    """Выбираем условия серии для данного DN. Исходная фраза остаётся в доказательствах."""
    if len(_DN.findall(text)) < 2:
        return text
    sections = []
    for field in text.split(";"):
        if not _DN.search(field):
            sections.append(field.strip())
            continue
        if not dn or not dn.isdecimal():
            continue
        pair = re.match(r"\s*(.+?\s*(?:=|[–—])\s*)(.+)", field)
        label, values = (pair[1], pair[2]) if pair else ("", field)
        cursor = 0
        for match in _DN.finditer(values):
            value = values[cursor : match.start()].strip(", ")
            if "=" in value:
                key, value = value.split("=", 1)
                label = key.strip() + " = "
            if int(match[1]) <= int(dn) <= int(match[2] or match[1]):
                sections.append(f"{label}{value.strip()}")
            cursor = match.end()
    return "; ".join(sections)


def _group_facts(group: str, description: str, source: str) -> list:
    facts = []
    patterns = (
        (r"\bPN\s*=?\s*(\d+(?:[.,]\d+)?)\s*бар", "Номинальное давление", "бар"),
        (r"\b[ТT]\s*(?:макс|max)\.?\s*=?\s*([–−-]?\d+)\s*°[СC]", "Максимальная температура", "°C"),
        (r"резьбо[йю]\s*([МM]\d+\s*[×хx]\s*\d+(?:[.,]\d+)?)", "Присоединительная резьба", None),
        (r"выносным датчиком дли[н]{1,2}ой\s*(\d+)\s*м", "Длина датчика", "м"),
        (r"для установки на клапаны Ридан\s+([A-Z]+-[A-Z]+)\s+[сc] ", "Совместимый клапан", None),
    )
    for pattern, name, unit in patterns:
        if match := re.search(pattern, group, re.I):
            value = match[1]
            if name == "Присоединительная резьба":
                value = re.sub(r"\s*[хx×]\s*", "×", value)
            facts.append(fact(name, value, unit, source, quote=match[0]))
    if match := _MATERIAL.search(group):
        key = "Материал корпуса" if "корпус" in match[0].lower() else "Материал"
        facts.append(fact(key, match[3].strip(), None, source, quote=match[0]))
        if match[2]:
            facts.append(fact("Материал диска", match[3].strip(), None, source, quote=match[0]))
        for field, role in (
            ("диск", "диска"),
            ("седло", "седла"),
            ("пилотный контур", "пилотного контура"),
            ("пластины", "пластин"),
        ):
            if detail := re.search(rf"[,;] {field}\s*[—:]\s*([^;.,]+)", group, re.I):
                facts.append(
                    fact(f"Материал {role}", detail[1].strip(), None, source, quote=detail[0])
                )
    if sensor := re.search(
        r"жидкостным (встроенным|выносным) температурным датчиком", description, re.I
    ):
        facts += [
            fact("Тип датчика", "жидкостный", None, "Описание", quote=sensor[0]),
            fact(
                "Исполнение",
                "встроенное" if sensor[1].lower().startswith("встр") else "выносное",
                None,
                "Описание",
                quote=sensor[0],
            ),
        ]
    if tube := re.search(r"Импульсная трубка\s+(\d+(?:[.,]\d+)?)\s*м\b", description, re.I):
        facts.append(fact("Длина", tube[1], "м", "Описание", quote=tube[0]))
    return facts


def _parameter(title: str, value: str, source: str) -> dict:
    header = re.sub(r"(?<=[а-яё])-(?=[а-яё]{3})", "", title).replace("ºС", "°С")
    unit = None
    if match := _UNITS.search(header):
        unit = _UNIT_NAMES.get(match[1], match[1])
        header = header[: match.start()].strip()
    return fact(_RENAMES.get(header.casefold(), header), value, unit, source, header=title)


def _dimensions(book: dict, pdf: dict, cell: str) -> list:
    """У Excel для трёх осей общая подпись, у PDF есть нижний ярус."""
    headers = pdf.get("headers", [])
    axes = ("Высота", "Ширина", "Длина")
    observed = [a for t in headers for a in axes if t.lower().endswith(a.lower())]
    if observed != list(axes):
        raise ValueError(f"{book['sheet']}!{cell} — не подтверждён порядок габаритов RP.HE")
    return [
        (f"{axis}, мм", book["values"][col], f"{col}{book['row']}")
        for i, axis in enumerate(axes)
        if (col := chr(ord(cell[0]) + i)) in book["values"]
    ]


def description(book: dict, pdf: dict, warnings: list[str]) -> dict:
    path = pdf["path"]
    prefix = f"{book['sheet']}!"
    columns = []
    for title, value, cell in book["fields"]:
        if title.startswith("Габаритные размеры"):
            columns.extend(_dimensions(book, pdf, cell))
        else:
            columns.append((title, value, cell))
    type_name = next((v for t, v, _ in columns if _MODEL.fullmatch(t)), None)
    model = (
        type_name
        if type_name
        and len(type_name.split()) < 7
        and type_name not in {"Ридан", "Гильза", "Переходник", "—", "–", "-"}
        and " для " not in type_name.casefold()
        and not type_name.startswith(("Материал ", "Комплект ", "Охладитель ", "Датчик "))
        else None
    )
    original = next((v for t, v, _ in columns if t in ("Описание", "Наименование")), None)
    header = pdf["group"]
    book_group = (book["groups"] or [""])[-1]
    if (
        model
        and model in book_group
        and header
        and model not in header
        and (any(t.startswith("Габаритные размеры") for t, _, _ in book["fields"]))
    ):
        warnings.append("Маркировка группового заголовка PDF отличается от типа в строке")
        header = ""
    if not header:
        header = book_group
    source = (
        f"PDF стр. {pdf['page']}, группа"
        if header == pdf["group"] and header
        else (f"{prefix}{book['header']}, группа")
    )
    dn = next((v for t, v, _ in columns if re.match(r"^DN\s*,", t)), None)
    title = _scope(header, dn)
    parts = [title or path[-1], book["code"]]
    params = []
    for label, value, cell in columns:
        if not value or value in {"–", "—", "-"}:
            continue
        if _MODEL.fullmatch(label) or label in ("Описание", "Наименование"):
            if value not in parts:
                parts.append(value)
        else:
            parts.append(f"{label} {value}")
            if label != "Состав комплекта":
                params.append(_parameter(label, value, prefix + cell))
    params.extend(_group_facts(title, original or "", source))
    return dict(
        name=" ".join(", ".join(p for p in parts if p).split()),
        original=original or type_name or title or path[-1],
        model=model,
        group=" / ".join(path),
        params=params,
        group_title=title,
    )
