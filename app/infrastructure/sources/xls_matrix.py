# app/infrastructure/sources/xls_matrix.py
"""Матрицы BIFF с невидимыми листами и ошибками кэша формул. Без выполнения макросов."""

from io import StringIO

import xlrd
from xlrd.biffh import XLRDError

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.matrix_book import Grid, Span
from app.infrastructure.sources.price_formats import file_format, inspect_document


class BinaryGrid(Grid):
    def __init__(self, sheet, settings, checkpoint):
        self.title = sheet.name.strip()
        self.height, self.width = sheet.nrows, sheet.ncols
        self.hidden = bool(sheet.visibility)
        self.spans, self.cells = {}, {}
        size = 0
        for top, bottom, left, right in sheet.merged_cells:
            size += (bottom - top) * (right - left)
            if size > settings.upload_max_cells:
                raise SourceFormatError("Превышен предел площади объединений XLS")
            span = Span(top + 1, bottom, left + 1, right)
            for i in range(top + 1, bottom + 1):
                for j in range(left + 1, right + 1):
                    self.spans[i, j] = span
        for i in range(self.height):
            if i % 256 == 0:
                checkpoint(0, None)
            for j, kind in enumerate(sheet.row_types(i)):
                if kind not in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
                    cell = sheet.cell(i, j)
                    if kind == xlrd.XL_CELL_ERROR:
                        cell.value = xlrd.error_text_from_code.get(cell.value, "#ERROR!")
                    elif kind == xlrd.XL_CELL_NUMBER and cell.value.is_integer():
                        cell.value = int(cell.value)
                    self.cells[i + 1, j + 1] = cell


class BinaryParser:
    def __init__(self, settings):
        self.settings = settings

    def parse_configured(self, path, config, checkpoint):
        if path.stat().st_size > self.settings.upload_max_bytes or file_format(path) != "xls":
            raise SourceFormatError("Ожидалась бинарная книга XLS допустимого размера")
        inspect_document(path, "xls", self.settings.price_pdf_max_pages)
        try:
            with xlrd.open_workbook(
                str(path), formatting_info=True, on_demand=True, logfile=StringIO()
            ) as book:
                if book.nsheets > self.settings.upload_max_sheets:
                    raise SourceFormatError("Превышен лимит листов XLS")
                return self.read_sheets(self.tables(book, checkpoint), checkpoint)
        except (XLRDError, OSError, ValueError, IndexError) as exc:
            raise SourceFormatError("Нарушена структура матричного XLS") from exc

    def tables(self, book, checkpoint):
        total = 0
        for i in range(book.nsheets):
            sheet = book.sheet_by_index(i)
            total += sheet.nrows * sheet.ncols
            if (
                sheet.ncols > 512
                or total > self.settings.upload_max_cells
                or sheet.nrows > self.settings.upload_max_rows
            ):
                raise SourceFormatError("Превышен лимит ячеек XLS")
            grid = BinaryGrid(sheet, self.settings, checkpoint)
            book.unload_sheet(i)
            yield grid
