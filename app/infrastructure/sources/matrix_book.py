# app/infrastructure/sources/matrix_book.py
"""Чтение ограниченных по размеру товарных матриц с сохранением геометрии Excel."""

import re
from collections import Counter
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from openpyxl.utils import column_index_from_string, get_column_letter

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.domain.catalog import json_value
from app.infrastructure.sources.santech.rules import prices
from app.infrastructure.sources.xlsx_structure import structure


def flat(value) -> str:
    return " ".join(str(value).split()) if value is not None else ""


def money(value) -> Decimal:
    number, status = prices(value)
    if status != "numeric":
        raise SourceFormatError(f"Ожидалась сумма, получено {value!r}")
    return Decimal(number)


def cents(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def decimal(value, field: str) -> Decimal:
    try:
        result = Decimal(str(value).strip().replace(",", "."))
        if not result.is_finite() or result < 0 or result >= 10**16:
            raise InvalidOperation
        return result
    except InvalidOperation as exc:
        raise ValueError(f"Некорректное значение {field}") from exc


def formula(cell, expected: Decimal, pattern: str, cached) -> str:
    """Проверяет разрешённую формулу и её кэш без выполнения выражений Excel."""
    value = cell.value
    if cell.data_type == "f":
        if not re.fullmatch(pattern, str(value).replace(" ", "").upper()):
            raise ValueError(f"Неизвестная формула {cell.coordinate}")
        value = cached
    if value is not None:
        observed = decimal(value, cell.coordinate)
        tolerance = max(Decimal("0.0000001"), expected * Decimal("0.00000000000001"))
        if abs(expected - observed) > tolerance:
            raise ValueError(f"Значение {cell.coordinate} расходится с расчётом")
        if cents(observed) == cents(expected):
            return cents(observed)
    elif cell.data_type != "f":
        raise ValueError("Отсутствует расчётное значение")
    return cents(expected)


@dataclass(frozen=True)
class Span:
    top: int
    bottom: int
    left: int
    right: int


class Grid:
    """Индексирует только фактические объединения. Обычные пустые ячейки остаются пустыми."""

    def __init__(self, sheet, shape, limit: int):
        self.title = sheet.title.strip()
        self.height = shape.rows
        self.hidden_rows = shape.hidden_rows
        self.hyperlinks = shape.hyperlinks
        self.outlines = shape.outlines
        self.width = shape.width
        self.merge_count = len(shape.merges)
        self.spans = {}
        self.cells = {}
        size = 0
        for m in shape.merges:
            size += (m.right - m.left + 1) * (m.bottom - m.top + 1)
            if size > limit:
                raise SourceFormatError("Превышен предел площади объединений Excel")
            span = Span(m.top, m.bottom, m.left, m.right)
            for r in range(m.top, m.bottom + 1):
                for c in range(m.left, m.right + 1):
                    self.spans[r, c] = span
        for row in sheet.iter_rows(max_row=shape.rows, max_col=shape.width):
            for cell in row:
                if cell.value is not None and cell.value != "":
                    self.cells[cell.row, cell.column] = cell

    def span(self, r, col):
        c = column_index_from_string(col)
        return self.spans.get((r, c), Span(r, r, c, c))

    def cell(self, r, col, *, direct=False):
        c = column_index_from_string(col)
        if not direct and (span := self.spans.get((r, c))):
            r, c = span.top, span.left
        return self.cells.get((r, c))

    def val(self, r, col, *, direct=False):
        cell = self.cell(r, col, direct=direct)
        return cell.value if cell is not None else None

    def text(self, r, col, *, direct=False):
        return flat(self.val(r, col, direct=direct))

    def anchor(self, r, col):
        span = self.span(r, col)
        return f"{get_column_letter(span.left)}{span.top}"

    def line(self, r):
        return {
            get_column_letter(c): json_value(cell.value)
            for c in range(1, self.width + 1)
            if (cell := self.cells.get((r, c))) is not None
        }


def grids(book, archive, settings, checkpoint, *, include_hidden=False, outlines=False):
    if len(book.worksheets) > settings.upload_max_sheets:
        raise SourceFormatError("Превышен лимит листов Excel")
    total = 0
    for sheet in book.worksheets:
        if not include_hidden and sheet.sheet_state != "visible":
            continue
        shape = structure(archive, sheet, settings, checkpoint, outlines=outlines)
        total += shape.rows * shape.width
        if total > settings.upload_max_cells:
            raise SourceFormatError("Превышен общий лимит ячеек Excel")
        checkpoint(0, None)
        yield Grid(sheet, shape, settings.upload_max_cells)


def finish(rows, version, checkpoint, extra, issues):
    if not rows:
        raise SourceFormatError("Товарные строки не найдены")
    keys = set()
    categories = {}
    for item in rows:
        key = item["source_key"]
        if key in keys and item["primary"]:
            raise SourceFormatError(f"Повтор ключа исполнения {key} на листе {item['sheet']}")
        keys.add(key)
        path = item["values"]["category_path"]
        for depth in range(1, len(path) + 1):
            part = tuple(path[:depth])
            categories.setdefault(
                part,
                dict(
                    kind="category",
                    sheet=item["sheet"],
                    row=item["row"],
                    level=depth,
                    path=list(part),
                    codes=[None] * depth,
                ),
            )
    levels = Counter(len(p) for p in categories)
    counts = dict(
        product_rows=len(rows),
        unique_items=len(keys),
        repeat_rows=len(rows) - len(keys),
        priced_rows=sum("numeric" in r["values"]["price_flags"].values() for r in rows),
        categorized_rows=len(rows),
        categories=len(categories),
        max_category_depth=max(levels),
        category_levels={str(k): v for k, v in levels.items()},
        errors=0,
        warnings=len(issues),
        **extra,
    )
    checkpoint(len(rows), len(rows))
    return SourcePriceList(None, rows, list(categories.values()), counts, issues, version)
