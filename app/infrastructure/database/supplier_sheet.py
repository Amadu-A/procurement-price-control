# app/infrastructure/database/supplier_sheet.py
"""Независимая сверка полос и координат в сохранённой книге поставщика."""

from collections import defaultdict

from openpyxl import load_workbook

from app.infrastructure.database.jobs import Conflict
from app.infrastructure.sources.gazovik import GazovikParser, canonical
from app.infrastructure.sources.gazovik_layout import layouts
from app.infrastructure.sources.matrix_book import flat
from app.infrastructure.storage import digest


def verify_gas(book, rows):
    """Идём от координаты модели вверх до ближайшей шапки своей полосы."""
    headings = defaultdict(list)
    for sheet in book.worksheets:
        for lane_no, lane in enumerate(layouts(sheet.title) or []):
            for n in range(1, sheet.max_row + 1):
                matches = []
                for col, marker, columns in lane:
                    cell = sheet[f"{col}{n}"]
                    if canonical(flat(cell.value)).startswith(canonical(marker)):
                        matches.append((len(marker), cell, columns))
                if matches:
                    _, cell, columns = max(matches, key=lambda m: m[0])
                    headings[sheet.title, lane_no].append((n, cell, columns))
    for row in rows:
        meta = row["source_details"]
        raw = row["raw"]
        n = row["row"]
        found = []
        for (tab, _), lane in headings.items():
            if tab != meta["sheet"]:
                continue
            start = next((x for x in reversed(lane) if x[0] <= n), None)
            if start and any(c.price == raw["price_column"] for c in start[2]):
                found.append(start[1])
        if (
            len(found) != 1
            or found[0].coordinate != meta["group_cell"]
            or flat(found[0].value) != meta["group"]
        ):
            raise Conflict(f"Неверная шапка {row['sheet']} / {n}")
        if (
            meta.get("payment_cell")
            and flat(book[meta["sheet"]][meta["payment_cell"]].value)
            != raw["source_terms"]["payment_note"]
        ):
            raise Conflict("Условие оплаты не подтверждено листом")


def parse(profile, files, config, storage, settings):
    result = {}
    for file in files:
        path = storage.path(file["path"])
        if digest(path) != file["sha256"]:
            raise Conflict("Хеш принятой книги изменился")
        parsed = GazovikParser(settings).parse_configured(path, config, lambda *_: None)
        book = load_workbook(path, data_only=True, keep_links=False)
        try:
            verify_gas(book, parsed.rows)
        finally:
            book.close()
        result[file["id"]] = parsed
    return result
