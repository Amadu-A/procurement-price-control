# app/infrastructure/sources/ridan/special_xlsx.py
"""Значения и границы объединённых ячеек в трёх самостоятельных книгах."""

from pathlib import Path
from zipfile import ZipFile

from defusedxml.ElementTree import fromstring
from openpyxl import load_workbook
from openpyxl.formula.translate import Translator
from openpyxl.utils import get_column_letter, range_boundaries
from openpyxl.worksheet._read_only import ReadOnlyWorksheet

from .special_common import Record, clean


class Sheet:
    def __init__(self, book: ZipFile, ws: ReadOnlyWorksheet):
        self.title = ws.title
        self.hidden = ws.sheet_state != "visible"
        self.hidden_rows: set[int] = set()
        self.rows: dict[int, dict[str, str]] = {}
        self.formulas: dict[str, str] = {}
        self.formats: dict[str, str] = {}
        self.merges: dict[tuple[int, str], tuple[int, str]] = {}
        root = fromstring(book.read(ws._worksheet_path), forbid_dtd=True)
        for merged in root.findall(".//{*}mergeCell"):
            x, y, right, bottom = range_boundaries(merged.attrib["ref"])
            if (right - x + 1) * (bottom - y + 1) > 100_000 or len(self.merges) > 250_000:
                raise ValueError(f"{self.title} — слишком большая область объединения")
            for i in range(y, bottom + 1):
                for j in range(x, right + 1):
                    self.merges[i, get_column_letter(j)] = (y, get_column_letter(x))
        last = 0
        shared = {}
        for row in root.findall(".//{*}sheetData/{*}row"):
            num = int(row.attrib["r"])
            if row.get("hidden") in ("true", "1"):
                self.hidden_rows.add(num)
            for cell in row:
                if not len(cell):
                    continue
                last = max(last, num)
                if (f := cell.find("{*}f")) is not None:
                    addr = cell.attrib["r"]
                    expression = "=" + (f.text or "")
                    if f.get("t") == "shared":
                        group = f.attrib["si"]
                        if f.text:
                            shared[group] = Translator(expression, origin=addr)
                        elif group in shared:
                            expression = shared[group].translate_formula(addr)
                    self.formulas[addr] = expression
        if not last:
            return
        if last > 50_000 or (ws.max_column or 0) > 256:
            raise ValueError(f"{self.title} — чрезмерный размер таблицы")
        for i, cells in enumerate(ws.iter_rows(max_row=last), 1):
            values = {}
            for c in cells:
                if c.value is None:
                    continue
                self.formats[c.coordinate] = c.number_format
                if value := clean(c.value):
                    values[c.column_letter] = str(c.value) if isinstance(c.value, float) else value
            if values:
                self.rows[i] = values

    def lookup(self, i: int, col: str) -> tuple[str, str]:
        line, letter = self.merges.get((i, col), (i, col))
        return self.rows.get(line, {}).get(letter, ""), f"{letter}{line}"

    def provenance(self, i: int, code_col: str, net_col: str, gross_col: str) -> Record:
        cells = self.rows[i]
        gross = gross_col + str(i)
        return {
            "code_column": code_col,
            "net_column": net_col,
            "gross_column": gross_col,
            "formula": self.formulas.get(gross),
            "number_format": self.formats.get(gross),
            "net_format": self.formats.get(f"{net_col}{i}"),
            "cells": cells,
            "net_cached": cells.get(net_col),
            "gross_cached": cells.get(gross_col),
        }


def worksheets(path: Path):
    with ZipFile(path) as book:
        if sum(item.file_size for item in book.infolist()) > 256 * 1024 * 1024:
            raise ValueError("Превышен объём XLSX")
        with path.open("rb") as stream:
            b = load_workbook(stream, read_only=True, keep_links=False, data_only=True)
            try:
                for ws in b.worksheets:
                    yield Sheet(book, ws)
            finally:
                b.close()
