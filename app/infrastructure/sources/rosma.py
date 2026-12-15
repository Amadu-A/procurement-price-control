# app/infrastructure/sources/rosma.py
"""Прайс РОСМА. Группы Excel, маркировки приборов и исходные условия до соглашения."""

import re
from collections import Counter
from decimal import ROUND_HALF_UP, Decimal

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.equipment import Positions, unique_date
from app.infrastructure.sources.generic import GenericParser
from app.infrastructure.sources.matrix_book import cents, decimal, grids
from app.infrastructure.sources.rosma_marking import (
    FITTING,
    ITEM,
    METAL,
    MODEL,
    SERIES,
    THREAD,
    device,
    thread,
)

BRAND = "РОСМА"
ACCESSORIES = (
    ("передний фланец", "Передний фланец"),
    ("фланец", "Фланец"),
    ("защитный кожух", "Защитный кожух"),
    ("вентильный блок", "Вентильный блок"),
    ("комплект переходников", "Комплект переходников"),
    ("катушка", "Катушка"),
    ("энергосберегающий", "Энергосберегающий коннектор"),
    ("мембрана", "Мембрана"),
    ("гильза", "Защитная гильза"),
    ("переходник", "Переходник"),
    ("игольчатый клапан", "Игольчатый клапан"),
    ("трехходовой", "Трёхходовой кран"),
    ("трубка", "Трубка"),
    ("бобышка", "Бобышка"),
    ("кронштейн", "Кронштейн"),
    ("прокладка", "Прокладка"),
    ("указатель", "Указатель"),
    ("скоба", "Скоба"),
    ("демпф", "Демпфер"),
    ("заглушка", "Заглушка"),
    ("рукав", "Рукав"),
    ("фитинг", "Фитинг"),
    ("охладитель", "Охладитель"),
    ("кабель", "Кабель"),
    ("набор", "Набор"),
    ("ответная часть", "Ответная часть"),
    ("комплект", "Комплект"),
)


def solenoid(name, group):
    m = re.match(r"СК-([12])([12])-(\d+)(?:-|$)", name)
    facts = {ITEM: "Соленоидный клапан", MODEL: name, SERIES: "СК"}
    if not m:
        return facts
    facts["Условный проход"] = str(int(m[3]))
    facts["Нормальное положение"] = "нормально закрытое" if m[1] == "1" else "нормально открытое"
    facts["Тип присоединения"] = "фланцевое" if "-ФЛ" in name else "резьбовое"
    if "НЕРЖ" in name:
        facts[METAL] = "Нержавеющая сталь"
    if re.fullmatch(r"СК-[12][12]-\d+(?:-НЕРЖ)?(?:-В)?", name):
        # Карта заказа стандартной серии прямого действия. Вторая цифра — питание.
        facts["Напряжение питания катушки"] = "220 В AC" if m[2] == "1" else "24 В DC"
        facts["Тип действия"] = "прямое"
        facts.setdefault(METAL, "Медный сплав")
        viton = name.endswith("-В")
        facts["Материал мембраны"] = "Витон" if viton else "Бутадиен-нитрильный каучук (NBR)"
        facts["Максимальная рабочая температура"] = ("120" if viton else "90", "°C")
        facts["Рабочее давление по средам"] = (
            "Воздух и газ 0–1 МПа, вода 0–0,7 МПа, масло 0–0,9 МПа"
        )
        facts[THREAD] = {
            "08": "G1/4",
            "15": "G1/2",
            "20": "G3/4",
            "25": "G1",
            "32": "G1 1/4",
            "40": "G1 1/2",
            "50": "G2",
        }.get(m[3])
    if "НЕПРЯМОГО" in group:
        facts["Тип действия"] = "непрямое"
    if "-ВД" in name and "1,6" in group:
        facts["Максимальное рабочее давление"] = ("1.6", "МПа")
    if "-ВТ" in name and "180" in group:
        facts["Максимальная рабочая температура"] = ("180", "°C")
    return facts


def accessory(name, path):
    low = name.lower()
    facts = {ITEM: next((v for k, v in ACCESSORIES if k in low), name.split()[0])}
    if name.startswith("Разделитель мембранный"):
        model = name.split()[2].rstrip(",")
        facts.update(
            {
                ITEM: "Мембранный разделитель",
                MODEL: model,
                SERIES: "РМ",
                "Тип разделителя": model.split("-")[1],
            }
        )
        if "фланц" in low:
            facts["Тип присоединения"] = "фланцевое"
        elif "три-клэмп" in low:
            facts["Тип присоединения"] = "три-клэмп"
        elif "резьба" in low:
            facts["Тип присоединения"] = "резьбовое"
    if name.startswith("ОС") and "ОХ" in name:
        facts[ITEM] = "Охладитель"
    if "нерж" in low:
        facts["Материал"] = "Нержавеющая сталь"
    elif "латун" in low:
        facts["Материал"] = "Латунь"
    if m := re.search(r"\bдля\s+([^,]+)", name):
        facts["Совместимость"] = m[1]
    if m := re.search(r"\bDN\s?(\d+)", name):
        facts["Условный проход"] = m[1]
    if m := re.search(r"\b[Ll]\s*=\s*(\d+)", name):
        facts["Длина"] = (m[1], "мм")
    if m := re.search(r"\bd\s*=\s*(\d+)", name):
        facts["Диаметр"] = (m[1], "мм")
    if m := re.search(r"(\d+)\s*В\b", name):
        facts["Напряжение питания"] = (m[1], "В")
    if m := re.search(r"(\d+(?:,\d+)?)\s*МПа", name):
        facts["Максимальное рабочее давление"] = (m[1], "МПа")
    if "IP" in name and facts[ITEM] != "Передний фланец" and (m := re.search(r"IP\d\d", name)):
        facts["Степень защиты"] = m[0]
    joints = name.split("резьба ")[-1]
    fittings = list(map(thread, FITTING.finditer(joints)))
    if fittings:
        facts[THREAD] = fittings[0]
        if len(fittings) > 1:
            facts["Присоединительная резьба 2"] = fittings[1]
            if re.search(r"внутр.*наруж", joints):
                facts["Резьба со стороны прибора"] = fittings[0] + " внутренняя"
                facts["Резьба со стороны среды"] = fittings[1] + " наружная"
    return facts


def detail(name, path):
    if name.startswith("СК-"):
        facts = solenoid(name, " ".join(path))
        return facts, name
    if facts := device(name, path):
        return facts, name
    return accessory(name, path), None


def amount(text, field):
    return decimal("".join(text.split()), field)


def parse_row(g, n, path, code, name, out, discounts):
    if not re.fullmatch(r"(?:\d{11}|УТ-\d{8})", code) or not path:
        raise SourceFormatError(f"{g.title} {n}: отсутствует группа или неверный код")
    retail = amount(g.text(n, "G", direct=True), "G")
    pct = g.text(n, "J", direct=True).strip("%")
    discount = decimal(pct, "J") if pct else None
    final = amount(g.text(n, "L", direct=True), "L")
    discounts[pct or "не указана"] += 1
    expected = (retail * (100 - (discount or 0)) / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    if final != expected:
        out.stats["discount_conflicts"] += 1
        out.issues.append(dict(sheet=g.title, row=n, message="Расхождение цены со скидкой"))
    facts, mpn = detail(name, path)
    parent = re.match(r"(ТМ(?:В)?-\d{3}[РТ])\b", path[-1])
    issue = None
    if parent and name.startswith("ТМ") and not name.startswith(parent[1]):
        issue = f"Приоритет маркировки строки над группой {path[-1]}"
        out.stats["group_conflicts"] += 1
    unit = "компл" if "комплект" in facts[ITEM].lower() or facts[ITEM] == "Набор" else "шт"
    if facts[ITEM] == "Кабель" and "1 метр" in path[-1]:
        unit = "м"
    row = out.add(
        g.title,
        n,
        "G" + str(n),
        g.line(n),
        name=name,
        brand=BRAND,
        identity=[code],
        mpn=mpn,
        unit=unit,
        facts=facts,
        path=path,
        price=retail,
        issue=issue,
        conditions={"item_code": code, "sku": code},
        extra=dict(
            source_group_path=path,
            source_discount=pct or None,
            discounted_gross=cents(final),
            marking=name,
            item_code=code,
            source_retail_gross=cents(retail),
        ),
    )
    row["values"]["model"] = facts.get(MODEL)
    if pct:
        out.stats["with_discount"] += 1
    if final > 0:
        out.stats["positive_discounted"] += 1
    if path[1] == "Дополнительное оборудование":
        out.stats["accessories"] += 1


class RosmaParser(GenericParser):
    version = "rosma-v1"

    def read_book(self, book, archive, config, checkpoint):
        if len(book.worksheets) != 1:
            raise SourceFormatError("Ожидался один лист РОСМА")
        g = next(
            grids(book, archive, self.settings, checkpoint, include_hidden=True, outlines=True)
        )
        head = next(
            (
                n
                for n in range(1, min(32, g.height) + 1)
                if g.text(n, "A") == "Код" and g.text(n, "D") == "Номенклатура"
            ),
            None,
        )
        if (
            not head
            or "Цена с НДС" not in g.text(head, "G")
            or "Скидка" not in g.text(head, "J")
            or "со скидкой" not in g.text(head, "L")
        ):
            raise SourceFormatError("Изменены колонки РОСМА")
        out = Positions(self.version, unique_date(g.line(1).values()), checkpoint)
        groups = []
        discounts = Counter()
        for n in range(head + 1, g.height + 1):
            lev = g.outlines.get(n, 0)
            code = g.text(n, "A", direct=True)
            name = g.text(n, "D", direct=True)
            if name:
                if lev > len(groups):
                    raise SourceFormatError(f"Неизвестная группа в строке {n}")
                parse_row(g, n, groups[:lev], code, name, out, discounts)
            elif code:
                if lev > len(groups) or re.fullmatch(r"(?:\d{11}|УТ-\d{8})", code):
                    raise SourceFormatError(f"Пропущен заголовок или товар в строке {n}")
                groups = groups[:lev] + [code]
                out.stats["headers"] += 1
                out.stats["groups_" + str(lev)] += 1
                if g.val(n, "G", direct=True):
                    out.stats["priced_headers"] += 1
        return out.result(discounts=dict(discounts))
