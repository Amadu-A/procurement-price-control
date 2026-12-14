# app/infrastructure/sources/kflex.py
"""Плоский каталог теплоизоляции К-ФЛЕКС с размерными и коммерческими единицами."""

import re
from collections import Counter
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.generic import GenericParser, product_row
from app.infrastructure.sources.matrix_book import cents, finish, flat, grids, money
from app.infrastructure.sources.santech.rules import identifier

VERSION = "kflex-insulation-v1"
HEAD = (
    "номер",
    "арт",
    "наименование",
    "толщина",
    "диаметр",
    "длина",
    "тип продукции",
    "форма",
    "тип",
    "признак",
    "упак",
    "ед. изм.",
    "кратность",
)
UNITS = {"м": "м", "кв.м": "м²", "м²": "м²", "шт": "шт.", "кор.": "коробка", "упак": "упак."}
NUMBER = r"\d+(?:[.,]\d+)?"
DIMENSIONS = re.compile(
    rf"(?<![\d.,])({NUMBER})\s*[xх×*]\s*({NUMBER})(?:\s*[xх×*]\s*({NUMBER}))?(?:\s*-\s*({NUMBER}))?",
    re.I,
)
COATING = re.compile(
    r"\b(?:AL CLAD|ALU(?: S)?|[IТ][CN] CLAD(?: (?:black|grey|BK|SR))?|TITANCLAD|WT CLAD|METAL|FOILGLASS|PVC(?: SE 90-3S| RS 590)?)\b",
    re.I,
)


def magnitude(value):
    s = flat(value).replace(",", ".")
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return Decimal(s)
    return None


def decimal_text(value):
    return format(value.normalize(), "f")


def facts_for(name, cells, article):
    group, form, series, feature = (flat(cells.get(k)) for k in "GHIJ")
    form = re.sub(r"^\d+\s+", "", form) or name.split()[0]
    kind = name.split()[0].casefold()
    facts = {}
    issues = []

    def put(label, value, unit=None):
        if value is not None and value != "":
            facts[label] = dict(
                name=label,
                value=decimal_text(value) if isinstance(value, Decimal) else str(value),
                unit=unit,
            )

    brand = (
        "K-FONIK"
        if "K-FONIK" in name.upper()
        else "K-FLEX"
        if re.search(r"K-\s*FLEX", name, re.I) or group.upper().startswith(("K-FLEX", "K-ROCK"))
        else None
    )
    put("Бренд", brand)
    put("Тип изделия", form)
    put("Товарная линейка", group)
    put("Серия", series)
    put("Техническое обозначение", article)
    coat = COATING.search(" ".join((feature, series, name)))
    if coat:
        put("Тип покрытия", coat[0].upper())
    if feature:
        put("Исполнение", feature.upper())
    if re.search(r"\bAD\b", " ".join((name, series, feature)), re.I):
        put("Самоклеящийся", "да")
    colors = {
        "black": "чёрный",
        "bk": "чёрный",
        "grey": "серый",
        "red": "красный",
        "blue": "синий",
        "silver": "серебристый",
        "sr": "серебристый",
        "white": "белый",
    }
    if m := re.search(r"\b(" + "|".join(colors) + r")\b", feature or name, re.I):
        put("Цвет", colors[m[1].casefold()])
    if re.search(r"с металлическим хомутом", name, re.I):
        put("Металлический хомут", "да")
    if m := re.search(rf"({NUMBER})\s*кг[/ ](?:м|m)[3³]", name + " " + series, re.I):
        put("Плотность", m[1], "кг/м³")
    thick, width, length = (magnitude(cells.get(k)) for k in "DEF")
    dims = DIMENSIONS.search(name)
    sizes = [magnitude(v) if v else None for v in dims.groups()] if dims else [None] * 4
    if kind == "тройник":
        if sizes[2] is not None:
            shell = series.upper() == "AL CLAD" and not feature
            part = sizes[:3] if shell else sizes[1:3]
            put("Размеры", "×".join(decimal_text(v) for v in part), "мм")
            if shell:
                thick = None
                if m := re.fullmatch(r"\d+TA(\d{3})(\d{3})", article, re.I):
                    if Decimal(m[1]) != sizes[0] or Decimal(m[2]) != sizes[2]:
                        issues.append("Размеры в обозначении артикула расходятся с наименованием.")
        elif width is not None:
            put("Внутренний диаметр изоляции", width, "мм")
    elif kind in ("лента", "пластина", "рулон", "лист", "мат"):
        put("Ширина", width, "мм")
        if length and sizes[3] and length == 1000 * sizes[3]:
            length = sizes[3]
        if kind == "рулон" and width and length:
            put("Площадь", width * length / 1000, "м²")
    elif kind in ("трубка", "цилиндр", "подвес", "угол"):
        if width and sizes[1] and width != sizes[1]:
            issues.append(f"Диаметр в E {width} мм, в наименовании {sizes[1]} мм.")
        else:
            put("Внутренний диаметр изоляции", width, "мм")
    elif kind == "муфта":
        put("Размер", flat(cells.get("E")))
    if group == "Покрытие" and (m := re.search(rf"({NUMBER})\s*(?:mic|мкм)", name, re.I)):
        stated = magnitude(m[1]) / 1000
        if thick is not None and stated != thick:
            issues.append(f"Толщина покрытия в D {thick} мм, в наименовании {m[1]} мкм.")
        else:
            put("Толщина покрытия", stated, "мм")
        thick = None
    if kind in (
        "тройник",
        "цилиндр",
        "трубка",
        "подвес",
        "угол",
        "лента",
        "рулон",
        "пластина",
        "лист",
        "мат",
    ):
        put("Толщина теплоизоляции", thick, "мм")
        put("Длина", length, "м")
    if m := re.search(rf"({NUMBER})\s*(gr|гр\.?|г|кг|мл|lt|л)\b", name, re.I):
        token = m[2].casefold().rstrip(".")
        put(
            "Вес" if token in ("gr", "гр", "г", "кг") else "Объем",
            m[1],
            {"gr": "г", "гр": "г", "lt": "л"}.get(token, token),
        )
    if m := re.search(r"\((\d+)\s*шт", name, re.I):
        put("Количество в упаковке", m[1], "шт")
    return facts, issues, brand


def packaging(cells, name, facts, quoted, issues):
    kind = flat(cells.get("K"))
    multiple = magnitude(cells.get("M"))
    terms = {
        "pack_informational": True,
        "packaging_kind": kind,
        "source_multiple": decimal_text(multiple) if multiple else None,
    }
    if not multiple:
        issues.append("В исходнике не указана кратность упаковки.")
    if kind not in ("упак", "короб") or not multiple:
        return terms, None
    package_unit = "коробка" if kind == "короб" or quoted == "коробка" else "упак."
    size = multiple
    content = quoted
    if quoted == "коробка":
        if "ST FRIGO" not in name.upper() or magnitude(cells.get("F")) != multiple:
            return terms, None
        content = "м"
    elif quoted == "упак.":
        count = facts.get("Количество в упаковке", {}).get("value")
        if not count:
            return terms, None
        size = Decimal(count)
        content = "шт."
    terms["package_conversion"] = {
        "unit": package_unit,
        "content_unit": content,
        "quantity": decimal_text(size),
    }
    if quoted == "м" and name.casefold().startswith("трубка ") and (f := facts.get("Длина")):
        terms["piece_length_m"] = f["value"]
    return terms, decimal_text(size)


class KflexParser(GenericParser):
    def read_book(self, book, archive, config, checkpoint):
        rows = []
        issues = []
        groups = Counter()
        units = Counter()
        day = None
        for grid in grids(book, archive, self.settings, checkpoint):
            if tuple(grid.text(1, c).casefold() for c in "ABCDEFGHIJKLM") != HEAD:
                raise SourceFormatError(f"{grid.title}: изменилась структура прайса К-ФЛЕКС")
            title = grid.text(1, "N")
            match = re.search(r"\b(\d{2}\.\d{2}\.\d{4})\b", title)
            if not match or "с ндс" not in title.casefold():
                raise SourceFormatError("В заголовке цены отсутствует дата или режим НДС")
            effective = datetime.strptime(match[1], "%d.%m.%Y").date()
            if day and day != effective:
                raise SourceFormatError("В книге несколько дат цен")
            day = effective
            explicit = re.search(r"НДС\s*(\d+(?:[.,]\d+)?)\s*%", title, re.I)
            rate = magnitude(
                explicit[1] if explicit else (config.get("commercial") or {}).get("vat_rate")
            )
            for r in range(2, grid.height + 1):
                cells = grid.line(r)
                if not cells:
                    continue
                cell = grid.cell(r, "B")
                article = identifier(cell) if cell else None
                name = flat(cells.get("C"))
                quoted = UNITS.get(flat(cells.get("L")).casefold())
                if not all((article, name, quoted, cells.get("G"))):
                    raise SourceFormatError(
                        f"{grid.title}:{r}: нет артикула, группы, наименования или единицы цены"
                    )
                gross = Decimal(cents(money(cells.get("N"))))
                if gross <= 0:
                    raise SourceFormatError(f"{grid.title}:N{r}: цена должна быть положительной")
                facts, notes, brand = facts_for(name, cells, article)
                terms, pack = packaging(cells, name, facts, quoted, notes)
                if conversion := terms.get("package_conversion"):
                    quantity = Decimal(conversion["quantity"])
                    terms["pack_price"] = cents(
                        gross if quoted == conversion["unit"] else gross * quantity
                    )
                if kind := flat(cells.get("K")):
                    facts["Вид упаковки"] = dict(name="Вид упаковки", value=kind, unit=None)
                path = [flat(cells[c]) for c in "GHI" if flat(cells.get(c))]
                sizes = "; ".join(
                    f["value"] + " " + (f["unit"] or "")
                    for k, f in facts.items()
                    if k
                    in (
                        "Толщина теплоизоляции",
                        "Внутренний диаметр изоляции",
                        "Размеры",
                        "Ширина",
                        "Длина",
                        "Размер",
                    )
                )
                row = product_row(
                    dict(
                        name=name,
                        article=article,
                        mpn=article,
                        series=flat(cells.get("I")),
                        brand=brand,
                        size=sizes or None,
                        variant=facts["Тип изделия"]["value"],
                        execution=flat(cells.get("J"))
                        or facts.get("Тип покрытия", {}).get("value"),
                        unit=terms.get("package_conversion", {}).get("content_unit", quoted),
                        price_unit=quoted,
                        price_quantity="1",
                        pack_quantity=pack,
                        listed_price=cents(gross),
                        price_with_vat=cents(gross),
                        price_without_vat=cents(gross / (1 + rate / 100))
                        if rate is not None
                        else None,
                        vat_rate=rate,
                        vat_mode="included",
                        currency="RUB",
                    ),
                    {},
                    grid.title,
                    r,
                )
                row["values"]["category_path"] = path
                row["raw"].update(
                    sheet=grid.title,
                    row=r,
                    source_cells=cells,
                    price_cell=f"N{r}",
                    source_price=cells["N"],
                    param=list(facts.values()),
                    source_terms=terms,
                    diagnostics=notes,
                )
                issues.extend(dict(sheet=grid.title, row=r, message=n) for n in notes)
                rows.append(row)
                if len(rows) > self.settings.upload_max_rows:
                    raise SourceFormatError("Превышен лимит товарных строк")
                groups[path[0]] += 1
                units[quoted] += 1
                if r % 250 == 0:
                    checkpoint(len(rows), None)
        return replace(
            finish(
                rows,
                VERSION,
                checkpoint,
                dict(groups=dict(groups), price_units=dict(units)),
                issues,
            ),
            price_date=day,
        )
