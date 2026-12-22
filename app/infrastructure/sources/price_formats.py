# app/infrastructure/sources/price_formats.py
"""Чтение оригинальных CSV, XLS и PDF через общую модель табличного прайса."""

import codecs
import csv
from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager
from io import StringIO
from mmap import ACCESS_READ, mmap
from pathlib import Path
from struct import error as BinaryFormatError
from tempfile import TemporaryDirectory

import pypdfium2 as pdfium
import xlrd
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment
from openpyxl.worksheet.cell_range import CellRange
from xlrd.compdoc import CompDoc, CompDocError

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.pdf_prices import PDF_LOCK, pdf_rows

_OLE = bytes.fromhex("D0CF11E0A1B11AE1")


def csv_layout(sample: bytes) -> tuple[str, str]:
    encodings = (
        ["utf-16"] if sample.startswith((b"\xff\xfe", b"\xfe\xff")) else ["utf-8-sig", "cp1251"]
    )
    for encoding in encodings:
        try:
            text = codecs.getincrementaldecoder(encoding)().decode(sample)
        except UnicodeError:
            continue
        if any(ord(c) < 32 and c not in "\n\r\t" for c in text) or text.lstrip().startswith("<"):
            break
        choices = []
        for sep in (";", "\t", ",", "|"):
            try:
                widths = Counter(
                    len(row) for row in csv.reader(StringIO(text), delimiter=sep) if row
                )
            except csv.Error:
                continue
            score = max(
                ((count, width) for width, count in widths.items() if 1 < width <= 512),
                default=(0, 0),
            )
            if score[0] >= 2:
                choices.append((score, sep))
        if choices:
            return encoding, max(choices, key=lambda item: item[0])[1]
    raise SourceFormatError("Не удалось распознать табличный CSV", 200)


@contextmanager
def compound_document(path: Path):
    """Читает каталог потоков OLE, в том числе расположенный в конце файла."""
    try:
        with path.open("rb") as stream, mmap(stream.fileno(), 0, access=ACCESS_READ) as data:
            if data[28:34] not in {b"\xfe\xff\x09\x00\x06\x00", b"\xfe\xff\x0c\x00\x06\x00"}:
                raise SourceFormatError("Повреждён заголовок OLE", 200)
            yield CompDoc(data, logfile=StringIO())
    except SourceFormatError:
        raise
    except (
        CompDocError,
        BinaryFormatError,
        ValueError,
        IndexError,
        AssertionError,
        RecursionError,
    ) as error:
        raise SourceFormatError("Повреждён контейнер OLE", 200) from error


def compound_format(document: CompDoc) -> str:
    streams = {n.name.casefold() for n in document.dirlist if n.parent == 0 and n.etype == 2}
    word, excel = "worddocument" in streams, bool({"workbook", "book"} & streams)
    if word == excel:
        raise SourceFormatError("Не удалось различить потоки Word DOC и Excel XLS", 200)
    return "doc" if word else "xls"


def file_format(path: Path) -> str:
    with path.open("rb") as stream:
        sample = stream.read(65536)
    if sample.startswith(b"PK\x03\x04"):
        return "xlsx"
    if sample.startswith(_OLE):
        with compound_document(path) as document:
            return compound_format(document)
    if sample.lstrip().startswith(b"%PDF-"):
        return "pdf"
    csv_layout(sample)
    return "csv"


def inspect_document(path: Path, extension: str, max_pages: int) -> None:
    """Проверяет контейнер найденного документа до подтверждения подключения."""
    try:
        if extension == "pdf":
            with PDF_LOCK, pdfium.PdfDocument(path) as pdf:
                if not 0 < len(pdf) <= max_pages:
                    raise SourceFormatError("Число страниц PDF превышает допустимый предел", 200)
        if extension == "xls":
            book = xlrd.open_workbook(str(path), on_demand=True, logfile=StringIO())
            try:
                if not book.nsheets:
                    raise SourceFormatError("В файле XLS нет листов", 200)
            finally:
                book.release_resources()
    except SourceFormatError:
        raise
    except (
        pdfium.PdfiumError,
        xlrd.XLRDError,
        CompDocError,
        BinaryFormatError,
        ValueError,
        IndexError,
    ) as error:
        raise SourceFormatError(f"Не удалось открыть документ {extension.upper()}", 200) from error


class RowWriter:
    def __init__(self, book, settings, checkpoint):
        self.book = book
        self.settings = settings
        self.checkpoint = checkpoint
        self.rows = self.cells = 0

    def append(self, sheet, cells) -> None:
        self.rows += 1
        self.cells += len(cells)
        if (
            self.rows > self.settings.upload_max_rows + 128
            or self.cells > self.settings.upload_max_cells
            or len(cells) > 512
        ):
            raise SourceFormatError("Прайс превышает лимит строк или ячеек")
        if self.rows % 128 == 0:
            self.checkpoint(self.rows, None)
        sheet.append(cells)

    @staticmethod
    def cell(sheet, value):
        cell = WriteOnlyCell(sheet, value=value)
        if isinstance(value, str):
            if len(value) > 32767:
                raise SourceFormatError("Значение ячейки превышает допустимую длину")
            cell.data_type = "s"
        return cell

    def text_rows(self, rows, name: str) -> None:
        sheet = self.book.create_sheet(name)
        for row in rows:
            self.append(sheet, [self.cell(sheet, value) for value in row])

    def xls(self, path: Path, *, preserve_hidden: bool = False) -> None:
        """Переносит структуру XLS, включая видимость строк для профилей с аудитом дерева."""
        book = xlrd.open_workbook(
            str(path), formatting_info=True, on_demand=True, logfile=StringIO()
        )
        try:
            if book.nsheets > self.settings.upload_max_sheets:
                raise SourceFormatError("Превышен лимит листов XLS")
            for i, title in enumerate(book.sheet_names()):
                old = book.sheet_by_index(i)
                sheet = self.book.create_sheet(title)
                if (
                    old.ncols > 512
                    or old.nrows * old.ncols + self.cells > self.settings.upload_max_cells
                ):
                    raise SourceFormatError("Превышен лимит ячеек XLS")
                for number, info in old.rowinfo_map.items():
                    if info.outline_level and number < old.nrows:
                        sheet.row_dimensions[number + 1].outlineLevel = info.outline_level
                    if preserve_hidden and info.hidden and number < old.nrows:
                        sheet.row_dimensions[number + 1].hidden = True
                for row in old.get_rows():
                    cells = []
                    for item in row:
                        value = item.value
                        if item.ctype == xlrd.XL_CELL_DATE:
                            value = xlrd.xldate_as_datetime(value, book.datemode)
                        elif item.ctype == xlrd.XL_CELL_ERROR:
                            raise SourceFormatError("В прайсе XLS обнаружена ошибка Excel")
                        cell = self.cell(sheet, value)
                        style = book.xf_list[item.xf_index or 0]
                        if style.format_key in book.format_map:
                            cell.number_format = book.format_map[style.format_key].format_str
                        if indent := style.alignment.indent_level:
                            cell.alignment = Alignment(indent=indent)
                        cells.append(cell)
                    self.append(sheet, cells)
                # В XLS диапазоны уже заданы целиком. Попарная проверка в add
                # для десятков тысяч объединений даёт квадратичное время.
                sheet.merged_cells.ranges = {
                    CellRange(min_row=r0 + 1, max_row=r1, min_col=c0 + 1, max_col=c1)
                    for r0, r1, c0, c1 in old.merged_cells
                }
                book.unload_sheet(i)
        finally:
            book.release_resources()


@contextmanager
def tabular_price(path: Path, settings, config: dict, checkpoint: Callable):
    if path.stat().st_size > settings.upload_max_bytes:
        raise SourceFormatError("Прайс превышает допустимый размер")
    extension = file_format(path)
    if extension == "xlsx":
        yield path, extension
        return
    if extension == "doc":
        raise SourceFormatError("Для Word DOC укажите профиль соответствующего поставщика")
    inspect_document(path, extension, settings.price_pdf_max_pages)
    with TemporaryDirectory() as folder:
        converted = Path(folder) / "price.xlsx"
        book = Workbook(write_only=True)
        writer = RowWriter(book, settings, checkpoint)
        try:
            if extension == "xls":
                writer.xls(path, preserve_hidden=config.get("parser") == "rosma_xls")
            elif extension == "csv":
                with path.open("rb") as stream:
                    encoding, sep = csv_layout(stream.read(65536))
                with path.open(encoding=encoding, newline="") as text:
                    writer.text_rows(
                        csv.reader(text, delimiter=sep, strict=True), config.get("sheet") or "Прайс"
                    )
            else:
                writer.text_rows(
                    pdf_rows(path, settings, config, checkpoint), config.get("sheet") or "Прайс"
                )
            book.save(converted)
        except SourceFormatError:
            raise
        except (
            csv.Error,
            UnicodeError,
            xlrd.XLRDError,
            CompDocError,
            BinaryFormatError,
            ValueError,
            IndexError,
            OSError,
        ) as error:
            raise SourceFormatError(f"Не удалось прочитать прайс {extension.upper()}") from error
        finally:
            for sheet in book.worksheets:
                if not sheet.closed:
                    sheet.close()
                if sheet._writer and Path(sheet._writer.out).exists():
                    sheet._writer.cleanup()
            book.close()
        yield converted, extension
