# app/infrastructure/sources/kipa.py
"""Четыре структурированные таблицы оборудования КИПА, независимо от серии GRANDFAR."""

import re
from collections import Counter, defaultdict

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.generic import GenericParser, product_row
from app.infrastructure.sources.grandfar import Table, repeated, tables
from app.infrastructure.sources.grandfar_facts import watts
from app.infrastructure.sources.matrix_book import Grid, cents, decimal, finish, grids
from app.infrastructure.sources.pump_facts import equipment, speeds

DESCRIPTIONS = {
    "ЦНК": "циркуляционный трёхскоростной с мокрым ротором",
    "МНВ": "вертикальный многоступенчатый",
    "ИНК": "линейный циркуляционный",
    "ИНЛ": "линейный циркуляционный",
}


def read_item(grid: Grid, t: Table, n: int, model: str) -> dict:
    prefix = re.match("МНВН|МНВ|ЦНК|ИНК|ИНЛ", model)
    if not prefix or not model.startswith(grid.title):
        raise SourceFormatError(f"{grid.title}:{n}: неизвестная серия КИПА")
    series = prefix[0]
    f = equipment("КИПА", model, series)
    if grid.title == "МНВ":
        f.add("Тип насоса", "Центробежный")
        f.add("Конструкция", "Многоступенчатый")
        f.add("Ориентация", "Вертикальный")
    else:
        f.add("Тип насоса", "Циркуляционный")
        if series == "ЦНК":
            f.add("Тип ротора", "Мокрый")
        else:
            f.add("Исполнение", "Линейный")
    for label, (col, unit) in t.columns.items():
        cell = grid.val(n, col)
        value = format(cell, ".14g") if isinstance(cell, float) else grid.text(n, col)
        if series == "ЦНК" and label in {"Мощность", "Максимальный расход", "Максимальный напор"}:
            speeds(f, label, value, unit)
        else:
            f.read(label, value.replace("нерж. сталь", "нержавеющая сталь"), unit)
        if label == "Мощность" and not f.modes:
            f.extra["watts"] = watts(value.replace(",", "."), unit)
        if label == "Частота вращения":
            f.identity["execution"] = value
    price = decimal(grid.val(n, t.price), t.price + str(n))
    if not price:
        raise ValueError("нет цены")
    raw = dict(
        brand="КИПА",
        name=f"Насос {DESCRIPTIONS[grid.title]} КИПА {model}",
        mpn=model,
        model=model,
        series=series,
        unit="шт",
        price_unit="шт",
        price_quantity="1",
        currency="USD",
        vat_mode="included",
        listed_price=cents(price),
    )
    item = product_row(raw, {}, grid.title, n, chosen="listed_price")
    item["source_key"] = model
    item["values"].update(
        category_path=[grid.text(2, "C") or DESCRIPTIONS[grid.title], series], **f.identity
    )
    item["raw"].update(
        sheet=grid.title,
        row=n,
        columns=grid.line(n),
        price_cell=t.price + str(n),
        group=grid.line(2),
        param=f.params,
        modes=f.modes,
        technical=f.extra,
        source_terms=dict(single_gross_price=True),
    )
    return item


class KipaParser(GenericParser):
    version = "kipa-xlsx-v1"

    def read_book(self, book, archive, config, checkpoint):
        rows, issues = [], []
        models = defaultdict(list)
        for grid in grids(book, archive, self.settings, checkpoint):
            blocks = tables(grid)
            if grid.title not in DESCRIPTIONS or len(blocks) != 1:
                raise SourceFormatError(f"{grid.title}: неверная структура КИПА")
            t = blocks[0]
            required = {
                "ЦНК": {"Максимальный расход", "Максимальный напор"},
                "МНВ": {"Материал проточной части"},
            }.get(grid.title, {"Частота вращения"})
            if grid.title != "ЦНК":
                required = required | {"Номинальная производительность", "Номинальный напор"}
            if not required <= t.columns.keys():
                raise SourceFormatError(f"{grid.title}: отсутствуют обязательные параметры")
            for n in range(t.units_row + 1, grid.height + 1):
                model = grid.text(n, t.model, direct=True)
                if not model and not grid.text(n, t.price, direct=True):
                    continue
                try:
                    item = read_item(grid, t, n, model)
                except ValueError as exc:
                    raise SourceFormatError(f"{grid.title}:{n}: {exc}") from exc
                models[model].append(item)
                rows.append(item)
        for group in models.values():
            if len(group) > 1:
                repeated(group, issues)
        return finish(
            rows,
            self.version,
            checkpoint,
            dict(structured_only=True, series=dict(Counter(r["values"]["series"] for r in rows))),
            issues,
        )
