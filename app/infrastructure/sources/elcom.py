# app/infrastructure/sources/elcom.py
"""ЭЛКОМ. Розница из товарной таблицы и отдельный контроль исходного калькулятора."""

import re

from openpyxl import load_workbook
from openpyxl.utils import column_index_from_string

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.drive_facts import modes, normalize
from app.infrastructure.sources.equipment import Positions, unique_date
from app.infrastructure.sources.generic import GenericParser
from app.infrastructure.sources.matrix_book import decimal, flat, formula, grids

KINDS = (
    "Ферритовый фильтр",
    "Фильтр dU/dt",
    "Фильтр гармоник",
    "Синус-фильтр",
    "Шкаф сборных тормозных резисторов",
    "Пульт управления",
    "Крепёжное основание",
    "Карта протокола",
    "Карта Ethernet",
    "Комплект крепления пульта управления",
    "Конвертер Ethernet",
    "Плата энкодера",
    "Плата резольвера",
    "Комбинированная плата расширения",
    "Плата расширения",
    "Контроллер",
    "Частотный преобразователь",
)
NUM = r"(\d+(?:[.,]\d+)?(?:[-–/]\d+(?:[.,]\d+)?)?)"


def quantity(text, unit):
    if m := re.search(r"(?<![\w.-])" + NUM + r"\s*" + unit + r"\b", text, re.I):
        return normalize(m[1])


def accessory(text, kind, facts):
    if m := re.search(r"(?:для|к|УПП) (?:частотному преобразователю )?((?:ESQ-|N700E).*)", text):
        facts["Совместимое оборудование"] = m[1].removesuffix(" ROP7")
    if m := re.search(r"PROFIBUS|PROFINET|CANopen|Ethernet", text, re.I):
        facts["Протоколы связи"] = m[0]
    if "для преобразователей частоты ESQ/Hyundai" in text:
        facts["Совместимое оборудование"] = "ESQ/Hyundai"
    if kind.startswith("Креп"):
        return None
    if text.endswith(" ROP7"):
        return "ROP7"
    part = re.split(r" (?:для (?:ESQ|N700E)|к |\(в комплекте)", text)[0]
    if m := re.search(r"\b[A-Z][A-Z\d-]*\d[A-Z\d-]*(?: 01A)?\b", part):
        return m[0]
    return None


def extract(g, n, fields):
    def read(label):
        return g.text(n, fields[label]) if label in fields else ""

    text = g.text(n, "C")
    kind = g.text(n, "D") or next(
        (x for x in KINDS if text.replace("еж", "ёж").startswith(x)), None
    )
    if not kind:
        raise SourceFormatError(f"{g.title} C{n}: неизвестный тип")
    facts = {"Тип изделия": kind, "Серия": g.text(n, "E"), "Назначение": read("Применение")}
    issues = []
    model = g.text(n, "F")
    if g.title == "Прочее":
        model = accessory(text, kind, facts)
    else:
        suffix = text[len(kind) :].strip()
        inferred = suffix.split()[0].strip(",")
        if not model:
            model = inferred
            if g.title == "ПЧ ESQ":
                facts["Серия"] = "-".join(model.split("-")[:2])
        elif not re.search(
            re.escape(model.rstrip(".,")).replace(r"\ ", r"\s*") + r"(?![\w/])", text
        ):
            issues.append(f"Маркировка в названии {inferred} и колонке F {model} различается")
    facts["Модель"] = model.rstrip(".,") if model else None
    if "встроенный шунтирующий контактор" in text.lower():
        facts["Встроенный шунтирующий контактор"] = "да"
    if kind == "Тормозной резистор":
        if power := quantity(text, "Вт"):
            facts["Мощность резистора"] = (power, "Вт")
        if resistance := quantity(text, "Ом"):
            facts["Сопротивление"] = (resistance, "Ом")
    supply = read("В").removesuffix("В").strip()
    named = quantity(text, "В")
    if supply and named and normalize(supply) != named:
        issues.append(f"Напряжение в названии {named} В и столбце {supply} В различается")
    if supply or named:
        facts["Напряжение"] = (supply or named, "В")
    drive = g.title.startswith(("ПЧ ", "УПП "))
    power_field = "Мощность двигателя" if drive else "Мощность совместимого ПЧ"
    power = read("кВт") or quantity(text, "кВт")
    current = read("А") or quantity(text, "[АA]")
    if not drive and kind == "Шкаф сборных тормозных резисторов":
        power_field = "Мощность резистора"
    if g.title == "Прочее" and kind != "Шкаф сборных тормозных резисторов":
        power = None
    data = modes(facts, {power_field: (power, "кВт"), "Номинальный ток": (current, "А")})
    return facts, issues, data


def scan(g, cached, out):
    header = next(
        (
            i
            for i in range(1, min(64, g.height) + 1)
            if g.text(i, "B") == "Артикул" and g.text(i, "C").startswith("Полное")
        ),
        None,
    )
    if not header:
        raise SourceFormatError(f"Нет товарного заголовка {g.title}")
    fields = {flat(v).rstrip("*"): c for c, v in g.line(header).items()}
    retail = fields.get("Розничная цена, руб. (с НДС)")
    discount = fields.get("Ваша цена со скидкой, руб. (с НДС)")
    if not retail or not discount:
        raise SourceFormatError("Не распознаны условия ЭЛКОМ")
    col = column_index_from_string(discount)
    cache = {
        n: r[0]
        for n, r in enumerate(
            cached.iter_rows(min_col=col, max_col=col, max_row=g.height, values_only=True), 1
        )
    }
    for n in range(header + 1, g.height + 1):
        article = g.text(n, "B", direct=True)
        if not re.fullmatch(r"\d+(?:\.\d+){2,}", article):
            continue
        name = g.text(n, "C")
        cell = retail + str(n)
        price = decimal(g.val(n, retail), cell)
        expression = g.text(n, discount)
        pattern = rf"={cell}-{cell}\*\${discount}\$(\d+)"
        ref = re.fullmatch(pattern, expression)
        if not ref or int(ref[1]) >= n:
            raise SourceFormatError(f"Проверьте формулу {g.title} {discount}{n}")
        origin = g.val(int(ref[1]), discount)
        if link := re.fullmatch(r"=([A-Z]+)(\d+)", flat(origin)):
            origin = g.val(int(link[2]), link[1])
        fraction = decimal(origin, discount)
        if decimal(cache[int(ref[1])], discount) != fraction:
            raise SourceFormatError("Скидка расходится с кэшем калькулятора")
        if fraction > 1:
            raise SourceFormatError("Некорректная скидка в калькуляторе")
        computed = formula(g.cell(n, discount), price * (1 - fraction), pattern, cache[n])
        facts, issues, data = extract(g, n, fields)
        terms = dict(
            calculator_discount_percent=normalize(fraction * 100),
            calculator_price=computed,
            calculator_confirmed=False,
        )
        if status := fields.get("Складской статус"):
            terms["stock_status"] = g.text(n, status)
        model = facts["Модель"]
        brand = (
            "Hyundai"
            if g.title == "ПЧ Hyundai"
            else "ESQ"
            if g.title.endswith("ESQ") or "ESQ" in (model or "")
            else None
        )
        row = out.add(
            g.title,
            n,
            cell,
            g.line(n),
            name=name,
            article=article,
            brand=brand,
            mpn=model if not any("Маркировка" in s for s in issues) else None,
            identity=[article],
            path=[g.title, facts["Тип изделия"]],
            facts=facts,
            price=price,
            terms=terms,
            issue=" / ".join(issues),
            extra=dict(
                discount_cell=discount + ref[1],
                discount_cache=cache[n],
                source_discount=str(fraction * 100),
                discounted_gross=computed,
                modes=data,
            ),
        )
        row["values"]["model"] = model
        out.stats["calculator_verified"] += 1
        out.stats["discounted"] += bool(fraction)


class ElcomParser(GenericParser):
    version = "elcom-v1"

    def read_book(self, book, archive, config, checkpoint):
        day = unique_date([config["original_filename"].replace("_", " ")])
        out = Positions(self.version, day, checkpoint)
        cached = load_workbook(archive.fp, read_only=True, data_only=True, keep_links=False)
        try:
            titles = {s.strip(): s for s in book.sheetnames}
            for g in grids(book, archive, self.settings, checkpoint):
                scan(g, cached[titles[g.title]], out)
        finally:
            cached.close()
        if len(out.by_sheet) != 12:
            raise SourceFormatError("Не все товарные листы ЭЛКОМ распознаны")
        return out.result(date_source="filename")
