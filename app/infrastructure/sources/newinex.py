# app/infrastructure/sources/newinex.py
"""Тринадцать таблиц NEWINEX. OEM остаётся справочным условием продавца."""

import re
from decimal import Decimal

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.drive_facts import dimensions, modes, normalize
from app.infrastructure.sources.equipment import Positions
from app.infrastructure.sources.generic import GenericParser
from app.infrastructure.sources.matrix_book import cents, decimal, grids

POWER = "Мощность двигателя"
SUPPLY = re.compile(r"([13]) ФАЗ[АЫ] (\d+)\s*В", re.I)


def starter(g, n, code, facts, issues):
    heading = g.text(2, "A")
    facts["Тип изделия"] = "Устройство плавного пуска"
    facts["Серия"] = heading.split()[1]
    if "встроенным байпасом" in heading:
        facts["Встроенный байпас"] = "да"
    power = normalize(g.val(n, "B"))
    facts[POWER] = (power, "кВт")
    if (m := re.search(r"SRM-B-([\d.,]+)", code)) and normalize(m[1]) != power:
        issues.append("Число в модели отличается от мощности в колонке B")
    size, _, material = g.text(n, "C").partition(" ")
    facts["Размеры"] = (dimensions(size), "мм")
    if material:
        facts["Материал корпуса"] = material
    separate = "Монтажные" in g.text(3, "D")
    if separate:
        facts["Монтажные размеры"] = dimensions(g.text(n, "D"))
    facts["Масса"] = (normalize(g.val(n, "E" if separate else "D")), "кг")


def converter(g, n, supply, facts):
    if not supply:
        raise SourceFormatError("Не определена группа питания DST")
    facts.update(
        {
            "Тип изделия": "Преобразователь частоты",
            "Серия": g.title.split()[1].replace("-XX", ""),
            "Количество фаз": (supply[1], "шт"),
            "Входное напряжение": (supply[2], "В"),
        }
    )
    if "IP65" in facts["Модель"]:
        facts["Степень защиты"] = "IP65"
    for col, name in zip("EFGH", ("Высота", "Ширина", "Глубина", "Масса"), strict=True):
        if g.text(n, col):
            facts[name] = (normalize(g.val(n, col)), "кг" if col == "H" else "мм")
    return modes(
        facts,
        {
            "Номинальный входной ток": (g.val(n, "B"), "А"),
            "Номинальный выходной ток": (g.val(n, "C"), "А"),
            POWER: (g.val(n, "D"), "кВт"),
        },
    )


def accessory(g, n, code, facts, terms, extra, issues):
    if g.title == "Панели управления":
        facts["Тип изделия"] = "Панель управления"
        return
    if g.title in ("ЭМС фильтры", "Резисторы"):
        terms["stock_status"] = g.text(n, "B")
    if g.title == "Резисторы":
        facts["Тип изделия"] = "Тормозной резистор"
        if re.search(r"алл?юминий", g.text(2, "A"), re.I):
            facts["Материал корпуса"] = "алюминий"
        if m := re.fullmatch(r"(.+?)\s+(\d+) Вт (\d+) Ом", code):
            facts.update(
                {"Модель": m[1], "Мощность резистора": (m[2], "Вт"), "Сопротивление": (m[3], "Ом")}
            )
        elif (m := re.fullmatch(r"RXLG-(\d+)", code)) and m[1] == normalize(g.val(n, "C")):
            facts["Мощность резистора"] = (m[1], "Вт")
        else:
            issues.append("Мощность резистора не подтверждена")
        size, weight = "D", "E"
    else:
        size, weight = "E", "F"
        if g.title == "ЭМС фильтры":
            facts.update(
                {
                    "Тип изделия": "Входной ЭМС-фильтр",
                    "Модель": code.split()[0],
                    "Назначение": "входной",
                }
            )
            current, power = "C", "D"
        elif g.title in ("Входные дроссели", "Выходные дроссели"):
            kind = "Входной" if g.title.startswith("Вход") else "Выходной"
            facts.update(
                {
                    "Тип изделия": kind + " дроссель",
                    "Назначение": kind.lower(),
                    "Индуктивность": (normalize(g.val(n, "D")), "мГн"),
                }
            )
            current, power = "B", "C"
        else:
            raise SourceFormatError(f"Неизвестный лист NEWINEX {g.title}")
        facts["Номинальный ток"] = (normalize(g.val(n, current)), "А")
        extra["unverified_power"] = dict(
            value=g.val(n, power), label=g.text(3 if current == "C" else 2, power)
        )
        issues.append("Единица мощности в заголовке требует подтверждения")
    if g.text(n, size):
        facts["Размеры"] = (dimensions(g.text(n, size)), "мм")
    if g.text(n, weight):
        facts["Масса"] = (normalize(g.val(n, weight)), "кг")


def scan(g, out, currency):
    heading = next(
        (
            i
            for i in range(1, 8)
            if "код" in g.text(i, "A").lower() and "заказ" in g.text(i, "A").lower()
        ),
        None,
    )
    if not heading:
        raise SourceFormatError(f"Нет заказного кода на листе {g.title}")
    labels = g.line(heading)
    base = next((k for k, v in labels.items() if str(v).strip() in {"Прайс", "РРЦ"}), None)
    oem = next((k for k, v in labels.items() if str(v).strip() in {"OEM", "ОЕМ"}), None)
    if not base or not oem:
        raise SourceFormatError("Не распознаны Прайс и ОЕМ")
    supply = None
    for n in range(heading + 1, g.height + 1):
        code = g.text(n, "A", direct=True)
        if not code and not g.text(n, base, direct=True):
            continue
        if mode := SUPPLY.fullmatch(code):
            supply = mode
            continue
        if code == "Входные ЕМС фильтры":
            continue
        if not code:
            raise SourceFormatError("Цена NEWINEX без модели")
        price = decimal(g.val(n, base), base)
        special = decimal(g.val(n, oem), oem)
        terms = dict(
            oem_price=cents(special),
            oem_confirmed=False,
            price_labels={"listed_price": "Базовая цена"},
        )
        issues = []
        if not price or not special:
            raise SourceFormatError("Не подтверждены цены NEWINEX")
        percent = (1 - special / price) * 100
        terms["oem_discount_percent"] = str(percent.quantize(Decimal("0.000001")).normalize())
        out.stats["oem_prices"] += 1
        terms["oem_source_value"] = str(special)
        if special > price:
            issues.append("OEM превышает базовую цену")
        if not currency:
            terms["currency_unconfirmed"] = True
        extra = dict(
            source_period=out.stats.get("year_in_filename"),
            headers=labels,
            anchors={c: g.anchor(n, c) for c in "BCDEFGH" if g.val(n, c) is not None},
        )
        facts = {"Модель": code}
        if g.title.startswith("УПП "):
            starter(g, n, code, facts, issues)
        elif g.title.startswith("ПЧ "):
            extra["modes"] = converter(g, n, supply, facts)
            extra["supply_header"] = supply[0]
        else:
            accessory(g, n, code, facts, terms, extra, issues)
        row = out.add(
            g.title,
            n,
            f"{base}{n}",
            g.line(n),
            name=f"{facts['Тип изделия']} NEWINEX {code}",
            brand="NEWINEX",
            mpn=facts["Модель"],
            article=code,
            identity=[code],
            path=[facts["Тип изделия"], g.title],
            facts=facts,
            price=price,
            tariff="retail_price" if labels[base].strip() == "РРЦ" else "listed_price",
            currency=currency,
            vat="unknown",
            terms=terms,
            extra=extra,
            issue=" / ".join(issues),
        )
        row["values"]["model"] = facts["Модель"]


class NewinexParser(GenericParser):
    version = "newinex-v1"

    def read_book(self, book, archive, config, checkpoint):
        out = Positions(self.version, None, checkpoint)
        if year := re.search(r"(?<!\d)(20\d\d)(?!\d)", config.get("original_filename", "")):
            out.stats["year_in_filename"] = int(year[1])
        for g in grids(book, archive, self.settings, checkpoint):
            if g.title.startswith("Таблица по подбору"):
                continue
            scan(g, out, (config.get("commercial") or {}).get("currency"))
        if len(out.by_sheet) != 13:
            raise SourceFormatError("Ожидалось 13 товарных листов NEWINEX")
        return out.result()
