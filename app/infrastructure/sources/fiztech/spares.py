# app/infrastructure/sources/fiztech/spares.py
"""ЗИП ФИЗТЕХ. Собственные обозначения деталей и многомерные прайсы фурнитуры."""

import re
from collections import defaultdict
from decimal import Decimal
from statistics import median

from pdfplumber.page import Page

from .common import clean
from .equipment import Cell, characteristics, price_tables

_MODEL = re.compile(r"(?:Н?МП\d*(?:-У)?ф|ДМ\d+(?:-В?У)?ф|МТИф|ТБф)(?: Кс)?")
_DIAMETER = re.compile(r"d\.(\d+(?:,\s*\d+)*)")
_ACCESSORIES = {
    "ДЕМПФЕРЫ": "Демпфер",
    "УПЛОТНИТЕЛЬНЫЕ КОЛЬЦА": "Кольцо уплотнительное",
    "ВНЕШНИЕ УКАЗАТЕЛИ": "Указатель предельных значений",
    "ФЛАНЦЫ": "Фланец",
    "СОЕДИНИТЕЛЬНЫЕ РУКАВА": "Рукав соединительный",
    "КОМПЛЕКТЫ ДЛЯ МОНТАЖА": "Комплект для монтажа",
    "КРОНШТЕЙНЫ": "Кронштейн",
    "КРЕПЁЖНЫЕ СКОБЫ": "Скоба крепёжная",
    "ЗАЩИТНЫЕ РЕЗИНОВЫЕ КОЖУХИ": "Защитный кожух",
    "ПРИСПОСОБЛЕНИЕ ДЛЯ СНЯТИЯ": "Приспособление для снятия стрелки",
}


def _diameters(text: str) -> list[str]:
    return [d.strip() for group in _DIAMETER.findall(text) for d in group.split(",")]


def _part(heading: str, cell: Cell) -> dict:
    desc = clean(cell.fields["Наименование комплектующих"])
    if not heading or not _MODEL.search(heading):
        raise ValueError(f"ФИЗТЕХ · неизвестная совместимость для {desc}")
    models = list(dict.fromkeys(_MODEL.findall(desc)))
    diameters = _diameters(desc)
    housings = _diameters(heading)
    details = {"Совместимость": heading, "Наименование детали": desc}
    remarks = []
    issues = []
    if models:
        details["Модель детали"] = ", ".join(models)
        if not set(models).intersection(_MODEL.findall(heading)):
            remarks.append("Собственная модель детали отличается от модели прибора")
    if diameters:
        if desc.startswith("Стекло"):
            details["Диаметр стекла, мм"] = diameters[0]
            if thickness := re.search(r"d\.\d+/(\d+)", desc):
                details["Толщина стекла, мм"] = thickness[1]
        else:
            details["Диаметр совместимого прибора, мм"] = ", ".join(diameters)
            if housings and set(diameters).isdisjoint(housings):
                issues.append("Не совпадают диаметры")
    if match := re.search(r"заливное отверстие (\d+)\s*мм", desc):
        details["Диаметр заливного отверстия, мм"] = match[1]
    if match := re.search(r"\bL\d+", desc):
        details["Длина"] = match[0]
    if match := re.search(r"\((СтН|Ст|МС)\)", desc):
        details["Материал"] = match[1]
    for key, pattern in (("Степень защиты", r"IP\d+"), ("Исполнение", r"исп\.? (\d+|[IVX]+)\b")):
        values = list(dict.fromkeys(re.findall(pattern, desc)))
        compatible = re.findall(pattern, heading)
        if values:
            details[key] = ", ".join(values)
            if compatible and set(compatible).isdisjoint(values):
                issues.append(f"{key} отличается от заголовка")
    # Общие упоры, заглушки и детали с собственным обозначением не зависят
    # от раздела совместимости. У безымянной детали сохраняем контекст.
    identity = {"part": re.sub(r"ф\.(?= )", "ф", desc)}
    name = desc
    if not (models or diameters or re.search(r"\b(?:Б\d+|[A-Z]+\d+\w*)\b", desc)):
        identity["device"] = heading
        name = f"{desc} для {heading}"
    row = cell.offer(heading, name, details.get("Модель детали", desc), details)
    row["identity"] = identity
    if issues or remarks:
        row["warning"] = "; ".join([*issues, *remarks]) + f" ({desc} / {heading})"
    if issues:
        row["review"] = True
    return row


def _clamps(heading: str, cell: Cell, model: str, lines: list[dict]) -> list[dict]:
    numbers = re.findall(r"№\s*(\d+)", model)
    legend = {}
    for line in lines:
        if line["top"] < cell.bbox[3]:
            continue
        match = re.search(
            r"Струбцина .*?№\s*(\d+)\s*\((\w+)\).*?для стрелки диаметром\s*([\d,]+)\s*мм",
            line["text"],
        )
        if match:
            if match[1] in legend:
                raise ValueError("ФИЗТЕХ · неоднозначная легенда струбцин")
            legend[match[1]] = (match[2], match[3], line["text"])
    if not numbers or set(numbers) != set(legend) or len(numbers) != len(legend):
        raise ValueError("ФИЗТЕХ · нет полного соответствия номеров и диаметров струбцин")
    result = []
    for number in numbers:
        material, diameter, note = legend[number]
        name = f"Струбцина для снятия стрелки №{number}"
        result.append(
            cell.offer(
                heading,
                f"{name}, Ø{diameter} мм, {material}",
                name,
                {
                    "Тип изделия": "Струбцина",
                    "Номер": number,
                    "Диаметр стрелки, мм": diameter,
                    "Материал": material,
                },
                notes=note,
            )
        )
    return result


def _accessory(heading: str, cell: Cell, lines: list[dict]) -> list[dict]:
    kind = next((v for k, v in _ACCESSORIES.items() if heading.startswith(k)), None)
    if not kind:
        raise ValueError(f"ФИЗТЕХ · неизвестная таблица фурнитуры {heading}")
    model = clean(cell.fields.get("Модель") or cell.fields.get("Название"))
    if model.startswith("Струбцина"):
        return _clamps(heading, cell, model, lines)
    features = {"Тип изделия": kind, **characteristics(cell)}
    if "ПОД ЗАКАЗ" in heading:
        features["Условия поставки"] = "под заказ"
    if model.startswith("СР") and cell.price:
        if not all(
            k in features for k in ("Материал", "Монтажная длина, м", "Максимальное давление")
        ):
            raise ValueError("ФИЗТЕХ · нет материала или размера рукава")
    selected = [
        v
        for k, v in features.items()
        if k.startswith(
            ("Исполнение", "Материал", "Диаметр корпуса", "Монтажная длина", "Размеры:")
        )
    ]
    prefix = model if model.startswith(kind) or "СНЯТИЯ" in heading else f"{kind} {model}"
    name = ", ".join([prefix, *selected])
    notes = []
    if re.search(r"руб\.1|НДС1", cell.columns[0]):
        notes = [
            line["text"]
            for line in lines
            if "сочленени" in line["text"] and line["top"] >= cell.bbox[3]
        ]
    return [cell.offer(heading, name, model, features, notes="\n".join(notes))]


def _outliers(rows: list[dict]) -> None:
    """Сравниваем только один ряд длин с неизменными материалом и давлением."""
    series = defaultdict(list)
    for row in rows:
        features = row["features"]
        if row["price"] and any(k.startswith("Монтажная длина") for k in features):
            key = (
                row["model"],
                tuple(
                    sorted(
                        (k, v) for k, v in features.items() if not k.startswith("Монтажная длина")
                    )
                ),
            )
            series[key].append(row)
    for group in series.values():
        if len(group) < 3:
            continue
        reference = median(Decimal(r["price"]) for r in group)
        for row in group:
            price = Decimal(row["price"])
            if not reference / 10 <= price <= reference * 10:
                row["review"] = True
                row["warning"] = (
                    f"Цена {row['raw_price']} резко отличается от медианы ряда {reference} ₽"
                )


def parse(page: Page) -> list[dict]:
    lines = page.extract_text_lines(return_chars=False)
    result = []
    for heading, cells in price_tables(page, page.find_tables()):
        rows = []
        for cell in cells:
            if "Наименование комплектующих" in cell.fields:
                rows.append(_part(heading, cell))
            else:
                rows.extend(_accessory(heading, cell, lines))
        _outliers(rows)
        result.extend(rows)
    return result
