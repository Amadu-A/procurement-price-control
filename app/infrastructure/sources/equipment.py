# app/infrastructure/sources/equipment.py
"""Общие наблюдения прайсов оборудования. Цена, координата и ключ исполнения независимы."""

import re
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date
from functools import lru_cache

from app.application.source_ports import SourceFormatError
from app.domain.catalog import fingerprint
from app.domain.characteristics import dictionary
from app.infrastructure.sources.generic import product_row
from app.infrastructure.sources.matrix_book import cents, decimal, finish, flat

MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()


def dates(value):
    text = flat(value).lower()
    for m in re.finditer(r"\b(\d{1,2})[./ ]+(\d{1,2}|[а-я]+)[./ ]+(\d{2}(?:\d\d)?)(?!\d)", text):
        if not m[2].isdigit() and m[2] not in MONTHS:
            continue
        month = int(m[2]) if m[2].isdigit() else MONTHS.index(m[2]) + 1
        if 1 <= month <= 12 and 1 <= int(m[1]) <= 31:
            yield date(int(m[3]) + (2000 if len(m[3]) == 2 else 0), month, int(m[1]))


def unique_date(values):
    found = {day for value in values for day in dates(value)}
    if len(found) != 1:
        raise SourceFormatError("Проверьте дату действия прайса")
    return found.pop()


@lru_cache(maxsize=16384)
def verified(name, value, unit):
    fact, problem = dictionary().fact(name, value, unit)
    if problem:
        raise SourceFormatError(f"{name} ({value} {unit or ''}): {problem}")
    return fact


def parameters(facts):
    result = []
    for name, val in facts.items():
        if val is None or val == "":
            continue
        value, unit = val if isinstance(val, tuple) else (val, None)
        result.append(verified(name, str(value), unit))
    return result


class Positions:
    """Сохраняет полную координату в исходных данных, порядковый номер внутри строки — только для БД."""

    def __init__(self, version, day, checkpoint):
        self.version, self.day, self.checkpoint = version, day, checkpoint
        self.rows = []
        self.issues = []
        self.stats = Counter()
        self.by_sheet = defaultdict(Counter)
        self.seen = Counter()
        self.cells = set()

    def add(
        self,
        sheet,
        n,
        cell,
        columns,
        *,
        name,
        brand,
        identity,
        facts,
        path,
        price,
        mpn=None,
        article=None,
        unit="шт",
        currency="RUB",
        vat="included",
        rate=None,
        terms=None,
        extra=None,
        conditions=None,
        primary=True,
        tariff="retail_price",
        manufacturer=None,
        issue=None,
        variants=False,
    ):
        if not name or not identity or not path:
            raise SourceFormatError(f"{sheet} {cell}: неизвестная номенклатура")
        self.seen[sheet, n] += 1
        seq = self.seen[sheet, n]
        if seq >= 10000 or variants and n > 214747:
            raise SourceFormatError("Превышен предел вариантов матрицы")
        if seq == 1:
            self.by_sheet[sheet]["lines"] += 1
        if (sheet, cell) not in self.cells:
            self.by_sheet[sheet]["cells"] += 1
            self.cells.add((sheet, cell))
        self.by_sheet[sheet]["observations"] += 1
        if len(self.rows) % 256 == 0:
            self.checkpoint(len(self.rows), None)
        body = dict(
            name=name,
            brand=brand,
            manufacturer=manufacturer,
            series=facts.get("Серия"),
            mpn=mpn,
            article=article,
            unit=unit,
            price_unit=unit,
            price_quantity="1",
            currency=currency,
            vat_mode=vat,
            vat_rate=rate,
            **(conditions or {}),
        )
        terms = {**({"price_date": self.day.isoformat()} if self.day else {}), **(terms or {})}
        if price == "по запросу":
            body[tariff] = price
        elif price is not None:
            value = decimal(price, cell)
            if value <= 0:
                raise SourceFormatError(f"{sheet} {cell}: цена должна быть положительной")
            body[tariff] = cents(value)
            if tariff == "retail_price":
                body.setdefault("discount_included", False)
                terms["retail_only"] = True
                terms.setdefault("price_labels", {}).update(
                    price_with_vat="Розничная цена с НДС",
                    price_without_vat="Розничная цена без НДС",
                    listed_price="Розничная цена",
                )
        row = product_row(body, {}, sheet, n * 10000 + seq if variants else n, chosen=tariff)
        row["primary"] = primary
        row["source_key"] = self.version.split("-v")[0] + "-" + fingerprint(identity)
        vals = row["values"]
        vals.update(category_path=path)
        if "Условный проход" in facts:
            vals["size"] = "DN" + str(facts["Условный проход"])
        if vals.get("discount_included") is not None:
            vals["discount_included"] = body["discount_included"]
        row["raw"].update(
            physical_row=n,
            price_cell=cell,
            columns=columns,
            param=parameters({"Бренд": brand, **facts}),
            source_terms=terms,
            **(extra or {}),
        )
        if issue:
            row["raw"]["issue"] = issue
            self.issues.append(dict(sheet=sheet, row=n, cell=cell, message=issue))
        self.rows.append(row)
        return row

    def result(self, **other):
        counts = dict(
            self.stats,
            sheets=len(self.by_sheet),
            sheet_counts={k: dict(v) for k, v in self.by_sheet.items()},
            source_rows=len(self.seen),
            price_cells=len(self.cells),
            **other,
        )
        doc = finish(self.rows, self.version, self.checkpoint, counts, self.issues)
        return replace(doc, price_date=self.day)
