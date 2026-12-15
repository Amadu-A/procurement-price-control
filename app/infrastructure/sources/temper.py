# app/infrastructure/sources/temper.py
"""Латунная арматура TEMPER. Отдельно сохраняем розницу и справочный калькулятор Excel."""

import re
from decimal import ROUND_CEILING, Decimal

from openpyxl import load_workbook

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.equipment import Positions, unique_date
from app.infrastructure.sources.generic import GenericParser
from app.infrastructure.sources.matrix_book import cents, decimal, formula, grids

CONNECTIONS = {
    "ВВ": "внутренняя / внутренняя",
    "ВН": "внутренняя / наружная",
    "НН": "наружная / наружная",
    "ВА": "внутренняя / наружная с американкой",
}
HANDLES = {"Б": "бабочка", "Р": "рычаг", "Ф": "флажок"}
DESIGNS = {
    "К": "компактный для сантехнических приборов",
    "М": "под манометр",
    "Т": "под датчик температуры",
}
SERIES = "Серия"
ITEM = "Тип изделия"


def inch(text):
    return re.sub(r"(?<=\d)\.(?=\d/)", " ", text.replace("”", '"').strip())


def common(notes):
    facts = {}
    if re.search(r"латунь", notes, re.I):
        facts["Материал корпуса"] = "Латунь"
    if m := re.search(r"Гаранти[^:]*:\s*(\d+)\s*лет", notes):
        facts["Гарантия"] = (m[1], "лет")
    if m := re.search(r"Сфера применения продукции:\s*([^\n]+)", notes):
        facts["Сфера применения"] = m[1]
    if m := re.search(r"Проход:\s*(\w+)", notes):
        facts["Тип прохода"] = m[1]
    if m := re.search(r"латунь по (ГОСТ \d+)", notes, re.I):
        facts["Стандарт материала"] = m[1]
    if m := re.search(r"ГОСТ Р \d+-\d{4}", notes):
        facts["Стандарт продукции"] = m[0]
    if m := re.search(r"Максимальная температура рабочей среды:\s*\+?(\d+)", notes):
        facts["Максимальная рабочая температура"] = (m[1], "°C")
    if "предварительной очистки воды" in notes:
        facts["Назначение"] = "Предварительная очистка воды"
    elif "Сфера применения" in facts:
        facts["Назначение"] = facts["Сфера применения"]
    if m := re.search(r"Материал сетки:\s*(.+?)\s*Материал уплотнения:\s*([^\n]+)", notes, re.S):
        facts["Материал сетки"] = m[1]
        facts["Материал уплотнения"] = m[2]
    return facts


def filter_facts(name, short, article, notes):
    m = re.search(r"DN\s*(\d+)\s*\(([^)]+)\)\s*PN\s*(\d+)", name)
    if (
        not m
        or not re.match(r"F2\d", article)
        or article[:3] not in short
        or not re.search(r"внутренняя\s*/\s*внутренняя", name)
    ):
        raise SourceFormatError(f"Проверьте маркировку фильтра {article}")
    dn, size, pn = m.groups()
    facts = {
        ITEM: "Фильтр сетчатый",
        SERIES: article[:3],
        "Условный проход": dn,
        "Номинальное давление": (pn, "бар"),
        "Присоединительный размер": inch(size),
        "Исполнение резьбы": CONNECTIONS["ВВ"],
    }
    cells = [
        v
        for lo, hi, v in re.findall(r"DN(\d+)\s*[-–]\s*(\d+):\s*(\d+)\s*мкм", notes)
        if int(lo) <= int(dn) <= int(hi)
    ]
    if len(cells) == 1:
        facts["Размер ячейки"] = (cells[0], "мкм")
    if length := re.search(r"L\s*=\s*(\d+)\s*мм", name):
        facts["Строительная длина"] = (length[1], "мм")
    return facts


def ball(g, n, name):
    series, dn, conn, design, handle, size, pn = (g.text(n, c).rstrip(".") for c in "BCDEFGH")
    if conn not in CONNECTIONS or handle not in HANDLES or design and design not in DESIGNS:
        raise SourceFormatError(f"{g.title} {n}: неизвестное исполнение крана")
    facts = {
        ITEM: "Кран шаровой",
        SERIES: series,
        "Условный проход": dn,
        "Номинальное давление": (pn, "бар"),
        "Тип рукоятки": HANDLES[handle],
        "Тип управления": "ручное",
        "Присоединительный размер": inch(size),
        "Исполнение резьбы": CONNECTIONS[conn],
        "Наличие американки": "да" if conn == "ВА" else "нет",
    }
    if design:
        facts["Конструктивное исполнение"] = DESIGNS[design]
    if re.search(r"[МM]20[хx×]1[,\.]5", name):
        facts["Резьба манометра"] = "M20×1,5"
    return facts


def scan(g, values, fraction, out):
    filters = g.title == "ФИЛЬТРЫ"
    label, code, mass, pack, retail, promo = "ACDEFG" if filters else "IJKLMN"
    if (
        g.text(3, code) != "Артикул"
        or "Розничная цена" not in g.text(3, retail)
        or "с НДС" not in g.text(3, retail)
    ):
        raise SourceFormatError("Изменены колонки латунной арматуры")
    notes = (
        "\n".join(
            g.text(n, "A", direct=True)
            for n in range(4, g.height + 1)
            if not g.text(n, code, direct=True)
        )
        .split("О компании")[0]
        .strip()
    )
    base = common(notes)
    for n in range(4, g.height + 1):
        name = g.text(n, label, direct=True)
        article = g.text(n, code, direct=True)
        if not (article and name):
            continue
        short = g.text(n, "B")
        facts = filter_facts(name, short, article, notes) if filters else ball(g, n, name)
        weight = g.text(n, mass)
        box = g.text(n, pack)
        facts.update(
            {
                **base,
                "Тип присоединения": "резьбовое",
                "Вес нетто": (weight, "г"),
                "Количество в упаковке": (box, "шт"),
                "Модель": article,
            }
        )
        amount = decimal(g.val(n, retail), retail)
        expected = (amount * (1 - fraction)).quantize(Decimal(1), rounding=ROUND_CEILING)
        formula_cell = g.cell(n, promo)
        source = "ВОДА!" if filters else ""
        pattern = rf"=ROUNDUP\({retail}{n}-{retail}{n}\*{source}\$O\$4,0\)"
        if not formula_cell:
            raise SourceFormatError(f"{article}: отсутствует результат калькулятора")
        value = formula(formula_cell, expected, pattern, values.get(n))
        out.stats["verified"] += 1
        path = [g.title, facts[SERIES]]
        out.add(
            g.title,
            n,
            f"{retail}{n}",
            g.line(n),
            name=name,
            brand="TEMPER",
            mpn=article,
            article=article,
            identity=[article],
            path=path,
            facts=facts,
            price=amount,
            conditions={"pack_quantity": box},
            extra=dict(
                source_group_path=path,
                source_discount=str(fraction * 100),
                discount_cell=(source or g.title + "!") + "O4",
                discounted_gross=value,
                discount_cache=values.get(n),
                notes=notes,
                short_name=short if filters else None,
                source_retail_gross=cents(amount),
            ),
        )
    if not out.by_sheet[g.title]["lines"]:
        raise SourceFormatError("Нет изделий TEMPER")


class TemperParser(GenericParser):
    version = "temper-brass-v1"

    def read_book(self, book, archive, config, checkpoint):
        tables = {
            g.title: g for g in grids(book, archive, self.settings, checkpoint, include_hidden=True)
        }
        if set(tables) != {"ВОДА", "ГАЗ", "ФИЛЬТРЫ"}:
            raise SourceFormatError("Не распознаны листы TEMPER")
        day = unique_date([str(config.get("original_filename", "")).replace("_", " ")])
        out = Positions(self.version, day, checkpoint)
        cached = load_workbook(archive.fp, read_only=True, data_only=True, keep_links=False)
        try:
            for g in tables.values():
                source = tables["ВОДА"] if g.title == "ФИЛЬТРЫ" else g
                fraction = decimal(source.val(4, "O"), "O4")
                if fraction >= 1:
                    raise SourceFormatError("Проверьте скидку O4")
                col = 7 if g.title == "ФИЛЬТРЫ" else 14
                data = {
                    i: row[0]
                    for i, row in enumerate(
                        cached[g.title].iter_rows(
                            min_col=col, max_col=col, max_row=g.height, values_only=True
                        ),
                        1,
                    )
                }
                scan(g, data, fraction, out)
        finally:
            cached.close()
        changed = book.properties.modified
        return out.result(
            date_source="filename", modified_at=changed.isoformat() if changed else None
        )
