# app/infrastructure/sources/econ_facts.py
"""Технические сведения из заголовков и товарных ячеек прайсов ЭКОН."""

import re
from dataclasses import dataclass
from decimal import Decimal

from app.application.source_ports import SourceFormatError
from app.domain.characteristics import decimal_text

# Заголовок группы определяет наименование оборудования, независимо от имени PDF.
GROUPS = {
    "Вентили сальниковые": "Вентиль сальниковый",
    "Вентили сильфонные": "Вентиль сильфонный",
    "Обратные клапаны": "Клапан обратный",
    "Фильтры": "Фильтр",
    "Поплавковые конденсатоотводчики": "Конденсатоотводчик поплавковый",
    "Термодинамические конденсатоотводчики": "Конденсатоотводчик термодинамический",
    "Термостатические конденсатоотводчики": "Конденсатоотводчик термостатический",
    "Биметаллические конденсатоотводчики": "Конденсатоотводчик биметаллический",
    "Прерыватель вакуума": "Прерыватель вакуума",
    "Регулирующие клапаны": "Клапан регулирующий",
    "Запорно-регулирующие клапаны": "Клапан запорно-регулирующий",
    "Редукционные клапаны": "Клапан редукционный",
}
TITLE = re.compile(r"^(" + "|".join(map(re.escape, GROUPS)) + r")\b", re.I)
SERIES = r"[А-ЯЁA-Z]{1,5}\d{3,5}"
ARTICLE = re.compile(rf"{SERIES}(?:\.[А-Яа-яЁёA-Za-z0-9/-]+)+")
GRADE = re.compile(r"(?:[ВС]Ч\s*\d+|СТ\s*\d+|\d+Х\d+Н\d+Т?)", re.I)
INCH = re.compile(r'G?(\d+(?:[- ]\d+)?(?:/\d+)?)\s*["″]', re.I)
NUMBER = r"\d+(?:[.,]\d+)?"
SERIES_CODES = frozenset(
    {
        "econ_valves_filters",
        "econ_steam_traps",
        "econ_control_soft",
        "econ_control_metal",
        "econ_pressure_reducing",
    }
)


def flat(text: str) -> str:
    return " ".join(text.split())


def number(text: str) -> str:
    return decimal_text(Decimal(text.replace(",", ".")))


@dataclass(frozen=True)
class Group:
    category: str
    kind: str
    series: str
    code: str
    title: str
    description: str
    heading: str
    tightness: str

    @classmethod
    def read(cls, lines: list[str], heading: str):
        for i in range(len(lines) - 1, -1, -1):
            title = TITLE.match(lines[i])
            series = re.search(rf"\b({SERIES})\b", lines[i])
            if title and series:
                break
        else:
            raise SourceFormatError("Над товарной таблицей ЭКОН не найден заголовок группы")
        category = title[1].capitalize()
        tightness = re.search(r"класс\s+герметичности\s+([IVX]+)\b", heading, re.I)
        soft = "запорно-регулирующие" in heading.lower()
        if category in {"Регулирующие клапаны", "Запорно-регулирующие клапаны"}:
            if not tightness:
                raise SourceFormatError("Не определён общий заголовок регулирующих клапанов")
            category = "Запорно-регулирующие клапаны" if soft else category
            code = "econ_control_soft" if soft else "econ_control_metal"
        elif category == "Редукционные клапаны":
            code = "econ_pressure_reducing"
        elif "конденсатоотводчики" in category.lower() or category == "Прерыватель вакуума":
            code = "econ_steam_traps"
        else:
            code = "econ_valves_filters"
        details = " ".join(lines[i + 1 :])
        return cls(
            category,
            GROUPS[category],
            series[1],
            code,
            lines[i],
            details,
            heading,
            tightness[1].upper() if tightness else "",
        )


def characteristics(group: Group, cells: list[str], column: str, filename: str):
    article, series, joint, body, pressure, variable, size, _ = map(flat, cells)
    pn = pressure.replace(" ", "")
    parts = INCH.fullmatch(size)
    if not pn.isdecimal() or not (size.isdecimal() or parts):
        raise SourceFormatError(
            f"{article}: неизвестное обозначение PN или присоединительного размера"
        )
    connections = {"ф/ф": "фланцевое", "р/р": "резьбовое"}
    if joint not in connections or not body or not series:
        raise SourceFormatError(f"{article}: неполное описание изделия ЭКОН")
    issues = []

    def conflict(field, stated, actual):
        issues.append(dict(field=field, group=stated, column=actual, article=article))

    if series != group.series:
        conflict("Серия", group.series, series)
        if article.partition(".")[0] == group.series:
            series = group.series
    if (m := re.search(r"\bPN\s*(\d+)", group.description, re.I)) and m[1] != pn:
        conflict("Номинальное давление", m[0], pn)
    bounds = re.findall(r"\bDN\s*(\d+)", group.description, re.I)
    if not parts and bounds and not int(bounds[0]) <= int(size) <= int(bounds[-1]):
        conflict("Условный проход", "–".join(bounds), size)
    if parts:
        inches = INCH.findall(group.description)

        def fraction(text):
            whole, _, part = text.replace(" ", "-").rpartition("-")
            a, _, b = part.partition("/")
            return Decimal(whole or 0) + Decimal(a) / Decimal(b or 1)

        if inches and not fraction(inches[0]) <= fraction(parts[1]) <= fraction(inches[-1]):
            conflict("Присоединительный размер", "–".join(inches), size)
    grade = GRADE.search(body)
    material = re.sub(r"высокопрочн\s*ы\s*й", "высокопрочный", body, flags=re.I)
    material = GRADE.sub("", material).strip().removesuffix(".")
    material = "нержавеющая сталь" if material == "нерж" else material
    params = []

    def fact(name, value, unit=None):
        params.append(dict(name=name, value=value, unit=unit))

    fact("Бренд", "ЭКОН")
    fact("Тип изделия", group.kind)
    fact("Серия", series)
    fact("Техническое обозначение", article)
    fact("Тип присоединения", connections[joint])
    fact("Номинальное давление", pn, "бар")
    fact("Материал корпуса", material)
    caption_grade = GRADE.search(group.description)
    if grade:
        fact("Марка материала", grade[0])
        if caption_grade and re.sub(r"\s", "", grade[0]) != re.sub(r"\s", "", caption_grade[0]):
            conflict("Марка материала", caption_grade[0], grade[0])
    if "корпуса и крышки" in group.description.lower():
        fact("Материал крышки", caption_grade[0] if caption_grade else material)
    dimension = f"G{parts[1]}″" if parts else f"DN{size}"
    if parts:
        fact("Присоединительный размер", dimension)
    else:
        fact("Условный проход", size, "мм")
    suffix = ["фланцевый" if joint == "ф/ф" else "резьбовой"]
    if column in {"Размер ячейки", "Максимальный перепад давления"}:
        if not re.fullmatch(NUMBER, variable):
            raise SourceFormatError(f"{article}: не заполнена характеристика «{column}»")
        unit = "мм" if column == "Размер ячейки" else "бар"
        fact(column, variable, unit)
        suffix.append(f"{'сетка' if unit == 'мм' else 'ΔP'} {variable} {unit}")
    elif column == "Тип уплотнения":
        seal = re.sub(r"у\s+плотнение", "уплотнение", variable)
        if not seal:
            raise SourceFormatError(f"{article}: не указано уплотнение")
        fact(column, seal)
        if "PTFE" in seal:
            fact("Материал уплотнения", "PTFE")
        suffix.append(seal)
    elif variable:
        suffix.append(variable)
    if group.tightness:
        fact("Класс герметичности", group.tightness)
        suffix.append(f"класс {group.tightness}")
    origin = group.title + " " + group.description
    if "электропривод" in group.title:
        drive = "аналоговый электропривод" if "аналогов" in group.title else "электропривод"
        if "3-х позиционным" in group.title:
            drive = "трёхпозиционный электропривод"
        fact("Тип привода", drive)
        suffix.append(drive)
        if m := re.search(r"\b(ЭП[АР]\d+(?:\.\d+)?)(?=\.)", article):
            fact("Модель привода", m[1])
            suffix.append(m[1])
        if v := re.search(r"\.(\d+)В\.", article):
            fact("Напряжение питания", v[1], "В")
    elif "пневмопривод" in group.title:
        fact("Тип привода", "пневмопривод")
        suffix.append("пневмопривод")
        if m := re.search(r"\.(ППМ\d+)(НЗ|НО)?\.", article):
            fact("Модель привода", m[1])
            if m[2]:
                fact("Нормальное положение", m[2])
        if positioner := re.search(r"позиционером\s+(ЭПП\d+)", origin):
            fact("Модель позиционера", positioner[1])
            suffix.append(positioner[1])
            if "без обратной связи" in origin:
                fact("Обратная связь", "нет")
            elif "с обратной связью" in origin:
                fact("Обратная связь", "есть")
                if m := re.search(r"(\d+)\s*[…–-]+\s*(\d+)\s*мА", origin):
                    fact("Сигнал обратной связи", f"{m[1]}–{m[2]}", "мА")
    if group.code == "econ_pressure_reducing":
        if "на пар" in group.title:
            fact("Рабочая среда", "пар")
            suffix.append("на пар")
        if "сальниковые" in group.title:
            fact("Исполнение", "сальниковое")
        if m := re.search(rf"Рвых\s*=\s*({NUMBER})\s*[-–…]+\s*({NUMBER})\s*бар", origin, re.I):
            span = f"{number(m[1])}–{number(m[2])}"
            fact("Диапазон настройки выходного давления", span, "бар")
            suffix.append(f"выходное давление {span.replace('.', ',')} бар")
    if match := re.search(rf"(?<!\w)({SERIES})(?!\w)", filename):
        if match[1] != group.series:
            conflict("Серия в имени файла", match[1], series)
    # Сохраняем расхождение с обозначением, не используем сегмент артикула как источник PN.
    if group.tightness and (m := re.match(r"^[^.]+\.[^.]+\.\d+\.(\d+)\.", article)) and m[1] != pn:
        conflict("Обозначение в артикуле / PN", m[1], pn)
    name = f"{group.kind} ЭКОН {series} {dimension} PN{pn}, {', '.join(suffix)} · {article}"
    return name, series, params, issues
