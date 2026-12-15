# app/infrastructure/sources/energy.py
"""Матрицы Энерготехномаша с проверкой исходных ссылок, кэшей и дилерских условий."""

import re
from decimal import Decimal

from openpyxl import load_workbook
from openpyxl.utils import column_index_from_string, get_column_letter

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.energy_models import BRAND, DN, ITEM, SERIES, designation, variants
from app.infrastructure.sources.equipment import Positions, dates, unique_date
from app.infrastructure.sources.generic import GenericParser
from app.infrastructure.sources.matrix_book import cents, decimal, flat, grids


def layout(g):
    if g.title in {"Датчики", "Разное"}:
        return g.title, "A", "D3"
    if g.title == "РТПД":
        return g.title, "A", "J2"
    if g.title == "УРРД":
        return g.title, "A", "K2"
    if "МИМ" in g.text(3, "A"):
        return "МИМ", "D", "J2"
    if "ЭИМ" in g.text(3, "A"):
        return "ЭИМ", "B", "H2"
    raise SourceFormatError(f"Неизвестный раздел {g.title}")


def discount(g, coord):
    pct = decimal(g.val(int(coord[1]), coord[0]), coord)
    notes = set()
    for cell in g.cells.values():
        if m := re.search(r"Дилерская скидка\s*[-–—]\s*([\d.,]+)\s*%", flat(cell.value)):
            notes.add(decimal(m[1], coord))
    if notes != {pct} or pct >= 100:
        raise SourceFormatError(f"{g.title}: проверьте скидку в {coord} и примечании")
    if not any("руб с ндс" in flat(c.value).lower() for c in g.cells.values() if c.row <= 6):
        raise SourceFormatError(f"{g.title}: не определён вид цены")
    return pct


def base_value(cell, cached):
    if cell is None or cached is None:
        return None
    if cell.data_type == "f":
        m = re.fullmatch(r"=(\d+(?:\.\d+)?)(/1\.2\*1\.22)?", str(cell.value))
        if not m:
            return None
        value = decimal(m[1], cell.coordinate)
        if m[2]:
            value = value / Decimal("1.2") * Decimal("1.22")
        if abs(value - decimal(cached, cell.coordinate)) > Decimal("0.000001"):
            return None
        return value
    return decimal(cached, cell.coordinate)


def reference(cell, coord):
    if cell is None or cell.data_type != "f":
        return None
    m = re.fullmatch(
        r"=([A-Z]+)(\d+)-\1\2/100\*\$" + coord[0] + r"\$" + coord[1],
        str(cell.value).upper().replace(" ", ""),
    )
    return (int(m[2]), m[1]) if m else None


def reciprocal(g, values, n, col, ref, coord, pct, actual, expected):
    """Требуются обратная ссылка того же листа, оба диаметра и оба совпадающих кэша."""
    if ref is None or ref[0] != n - 1 or n - 1 not in g.hidden_rows:
        return False
    other = ref[1]
    if abs(column_index_from_string(col) - column_index_from_string(other)) != 1:
        return False
    if reference(g.cell(n, other, direct=True), coord) != (n - 1, col):
        return False
    if not g.text(6, other, direct=True).isdigit() or g.text(6, other) == g.text(6, col):
        return False
    base = base_value(g.cell(n - 1, other, direct=True), values.get((n - 1, other)))
    reverse = values.get((n, other))
    return bool(
        base
        and reverse
        and abs(base * (100 - pct) / 100 - actual) < Decimal(".000001")
        and abs(decimal(reverse, other) - expected) < Decimal(".000001")
    )


def commercial(g, values, n, col, coord, pct, simple):
    cell = g.cell(n, col, direct=True)
    own = (n, "B") if simple else (n - 1, col)
    base_cell = g.cell(*own, direct=True)
    base = base_value(base_cell, values.get(own)) if simple or n - 1 in g.hidden_rows else None
    actual = decimal(values[n, col], cell.coordinate)
    expected = base * (100 - pct) / 100 if base else None
    ref = reference(cell, coord)
    status = "unconfirmed"
    if expected is not None:
        if (cell.data_type != "f" or ref == own) and abs(expected - actual) < Decimal(".005"):
            status = "verified"
        elif not simple and reciprocal(g, values, n, col, ref, coord, pct, actual, expected):
            status = "crossed"
    data = dict(
        base_cell=f"{own[1]}{own[0]}",
        base_expression=str(base_cell.value) if base_cell else None,
        base_cache=str(values.get(own)),
        original_expression=str(cell.value),
        original_cache=str(actual),
        discount_cell=coord,
        expected=cents(expected) if expected else None,
        status=status,
    )
    prices = {"Базовая цена с НДС": cents(base)} if base else {}
    terms = dict(
        discount_basis="supplier_base",
        discount_percent=str(pct),
        additional_prices=prices,
        price_labels={
            "price_with_vat": "Дилерская цена с НДС",
            "price_without_vat": "Дилерская цена без НДС",
        },
        vat_source="формула базы"
        if base and "/1.2*1.22" in str(base_cell.value)
        else "условия прайса",
    )
    if status == "unconfirmed":
        terms["unconfirmed_price"] = True
        terms["price_labels"]["Базовая цена с НДС"] = (
            "Базовая цена с НДС · дилерская не подтверждена"
        )
        prices["Исходная спорная цена"] = cents(actual)
        if expected:
            prices["Расчётная цена (не подтверждена)"] = cents(expected)
        return None, data, terms
    terms["discount_included"] = True
    if status == "crossed":
        prices["Цена до исправления ссылки"] = cents(actual)
        terms["corrected_reference"] = True
    return expected if status == "crossed" else actual, data, terms


def scan(g, values, out):
    family, anchor, coord = layout(g)
    pct = discount(g, coord)
    simple = family in {"Датчики", "Разное"}
    columns = (
        {"C": None}
        if simple
        else {
            get_column_letter(j): str(int(v))
            for (i, j), c in g.cells.items()
            if i == 6 and isinstance((v := c.value), (int, float)) and int(v) == v and v > 0
        }
    )
    out.stats["hidden_rows"] += len(g.hidden_rows)
    out.discounts[g.title] = str(pct)
    linked = set()
    for n in range(7, g.height + 1):
        model = g.text(n, anchor, direct=True)
        if not model or n in g.hidden_rows:
            continue
        for col, dn in columns.items():
            value = values.get((n, col))
            if not isinstance(value, (int, float)) or value <= 0:
                continue
            cell = f"{col}{n}"
            price, check, terms = commercial(g, values, n, col, coord, pct, simple)
            status = check["status"]
            linked.add((n - 1, col))
            out.stats[status] += 1
            out.stats[family] += 1
            out.stats["discount_" + str(pct)] += 1
            if status != "verified":
                error = (
                    "Исправлена встречная ссылка на соседний Ду"
                    if status == "crossed"
                    else "Дилерская цена не подтверждена"
                )
                out.issues.append(dict(sheet=g.title, row=n, cell=cell, message=error, **check))
            for facts in variants(g, n, model, family):
                if dn:
                    facts[DN] = dn
                out.add(
                    g.title,
                    n,
                    cell,
                    g.line(n),
                    name=designation(facts),
                    brand=BRAND,
                    identity=[BRAND, facts],
                    facts=facts,
                    path=[facts[ITEM], facts[SERIES]],
                    price=price,
                    mpn=facts.get("Модель"),
                    variants=not simple,
                    terms=terms,
                    rate="22",
                    tariff="price_with_vat",
                    conditions={"discount_included": True} if price else {},
                    extra=dict(
                        verification=check,
                        model_label=model,
                        header=g.line(4),
                        group=g.text(n, "A"),
                    ),
                )
    if not simple:
        for n in sorted(g.hidden_rows):
            for col in columns:
                if (n, col) not in linked and values.get((n, col)) is not None:
                    out.unpaired.append(
                        dict(
                            sheet=g.title,
                            cell=f"{col}{n}",
                            value=values[n, col],
                            expression=g.val(n, col, direct=True),
                        )
                    )
    if not out.by_sheet[g.title]["lines"]:
        raise SourceFormatError(f"{g.title}: раздел пуст")


class EnergyParser(GenericParser):
    version = "energotehnomash-v1"

    def read_book(self, book, archive, config, checkpoint):
        cache = load_workbook(archive.fp, read_only=True, data_only=True, keep_links=False)
        try:
            out = None
            for g, sheet in zip(
                grids(book, archive, self.settings, checkpoint, include_hidden=True),
                cache.worksheets,
                strict=True,
            ):
                day = unique_date(g.line(1).values())
                if out is None:
                    out = Positions(self.version, day, checkpoint)
                    out.unpaired = []
                    out.discounts = {}
                if day != out.day:
                    raise SourceFormatError("В листах указаны разные даты")
                values = {
                    (c.row, c.column_letter): c.value
                    for row in sheet.iter_rows(max_row=g.height, max_col=g.width)
                    for c in row
                    if c.value is not None
                }
                scan(g, values, out)
            if out is None:
                raise SourceFormatError("Пустая книга")
            filename_date = next(
                dates(str(config.get("original_filename", "")).replace("_", " ")), None
            )
            return out.result(
                unpaired_bases=out.unpaired,
                discounts=out.discounts,
                filename_date=str(filename_date) if filename_date else None,
                date_conflict=bool(filename_date and filename_date != out.day),
            )
        finally:
            cache.close()
