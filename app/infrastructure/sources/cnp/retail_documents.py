# app/infrastructure/sources/cnp/retail_documents.py
"""Параллельные таблицы одного издания CNP. Объединения читаем из XML книги,
границы печатных таблиц и видимые суммы — из структурного дерева и координат PDF.
"""

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from zipfile import ZipFile

import pymupdf
import pypdfium2 as pdfium
from lxml import etree
from openpyxl import load_workbook
from openpyxl.utils import column_index_from_string, range_boundaries
from pypdfium2 import raw

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.cnp.retail_marking import LEGENDS
from app.infrastructure.sources.pdf_prices import PDF_LOCK


def require(ok: object, reason: str) -> None:
    if not ok:
        raise SourceFormatError(f"CNP · {reason}")


def clean(text: str) -> str:
    return " ".join(text.split())


def key(text: str) -> str:
    return "".join(text.upper().translate(str.maketrans("СК", "CK")).split())


@dataclass
class Sheet:
    name: str
    rows: dict[int, dict[int, str]]
    origin: dict[tuple[int, int], tuple[int, int]]

    def value(self, n: int, col: int) -> str:
        row, i = self.origin.get((n, col), (n, col))
        return self.rows.get(row, {}).get(i, "")


def _sheet(archive: ZipFile, path: str, title: str, strings: list[str]) -> Sheet:
    rows = {}
    origin = {}
    hidden = set()
    with archive.open(path) as xml:
        for _, tag in etree.iterparse(
            xml, events=("end",), resolve_entities=False, no_network=True, load_dtd=False
        ):
            kind = etree.QName(tag).localname
            if kind == "col" and tag.get("hidden") in ("1", "true"):
                hidden.update(range(int(tag.get("min")), min(64, int(tag.get("max"))) + 1))
            elif kind == "row":
                n = int(tag.get("r"))
                require(n <= 50000, "Превышено число строк")
                if tag.get("hidden") not in ("1", "true"):
                    row = {}
                    for cell in tag.findall("{*}c"):
                        value = cell.findtext("{*}v")
                        if not value:
                            continue
                        c = column_index_from_string(cell.get("r").rstrip("0123456789"))
                        if c in hidden:
                            continue
                        require(c <= 64, "Неожиданная ширина таблицы")
                        row[c] = clean(strings[int(value)] if cell.get("t") == "s" else value)
                    if any(row.values()):
                        rows[n] = row
                tag.clear()
            elif kind == "mergeCell":
                a, b, last, end = range_boundaries(tag.get("ref"))
                require(
                    1 <= a <= last <= 64
                    and 1 <= b <= end <= 50000
                    and (end - b + 1) * (last - a + 1) + len(origin) <= 250000,
                    "Недопустимый диапазон объединения",
                )
                for i in range(b, end + 1):
                    for j in range(a, last + 1):
                        origin[i, j] = (b, a)
    require(rows, f"Пустой лист {title}")
    return Sheet(title, rows, origin)


def workbook(path: Path) -> dict[str, Sheet]:
    with path.open("rb") as stream, ZipFile(path) as archive:
        book = load_workbook(stream, read_only=True, data_only=True, keep_links=False)
        try:
            require(1 < len(book.worksheets) <= 120, "Недопустимое число листов")
            return {
                s.title.strip(): _sheet(archive, s._worksheet_path, s.title, s._shared_strings)
                for s in book
                if s.sheet_state == "visible"
            }
        finally:
            book.close()


type Cell = tuple[int, str, list[float]]
type Table = list[list[Cell]]


def _tagged_text(doc: pymupdf.Document, pdf: pdfium.PdfDocument) -> dict[int, dict[int, Cell]]:
    """Идентификатор MCID связывает именно эту ячейку с её исходной страницей."""
    data = {}
    for i in range(len(doc)):
        pg = pdf[i]
        layer = pg.get_textpage()
        try:
            texts = defaultdict(str)
            coords = {}
            count = 0
            for obj in pg.get_objects(filter=[raw.FPDF_PAGEOBJ_TEXT]):
                count += 1
                require(count <= 40000, "Слишком много объектов на странице")
                obj.textpage = layer
                code = raw.FPDFPageObj_GetMarkedContentID(obj)
                if code > 0:
                    texts[code] += obj.extract()
                    coords.setdefault(code, [round(v, 1) for v in obj.get_bounds()])
            data[doc[i].xref] = {
                n: (i + 1, clean(s), coords[n]) for n, s in texts.items() if clean(s)
            }
        finally:
            layer.close()
            pg.close()
    return data


def _refs(doc: pymupdf.Document, ref: int) -> list[int]:
    return [int(x) for x in re.findall(r"(\d+) 0 R", doc.xref_get_key(ref, "K")[1])]


def _tables(doc: pymupdf.Document, ref: int, data: dict[int, dict[int, Cell]]) -> Table:
    rows = []
    for table in _refs(doc, ref):
        if doc.xref_get_key(table, "S")[1] != "/Table":
            continue
        for line in _refs(doc, table):
            cells = []
            for cell in _refs(doc, line):
                page = doc.xref_get_key(cell, "Pg")[1]
                tag = doc.xref_get_key(cell, "K")[1]
                if page != "null" and tag.isdigit():
                    item = data[int(page.split()[0])].pop(int(tag), None)
                    if item:
                        cells.append(item)
            if cells:
                rows.append(sorted(cells, key=lambda t: t[2][0]))
    return rows


def _contents(page: pymupdf.Page) -> dict:
    """Содержание распечатано отдельно. Номер из него нужен только для сверки."""
    rows = defaultdict(list)
    for block in page.get_text("dict", flags=0)["blocks"]:
        for line in block["lines"]:
            x, y, right, bottom = line["bbox"]
            value = clean("".join(item["text"] for item in line["spans"]))
            if not value:
                continue
            mid = (y + bottom) / 2
            pos = next((k for k in rows if abs(mid - k) < 3), mid)
            rows[pos].append((x, value))
    result = {}
    for values in rows.values():
        parts = [s for _, s in sorted(values)]
        if len(parts) < 2 or not parts[-1].isdigit():
            continue
        label = parts[0]
        if label == "NISO" and any("нержавеющ" in s for s in parts):
            label += " нерж."
        require(key(label) not in result, "Повтор в оглавлении " + label)
        result[key(label)] = {"title": " ".join(parts[:-1]), "printed_start": int(parts[-1])}
    return result


def _title(name: str, contents: dict, first: str) -> dict:
    alias = {
        "CMS(L)-II NEW": "CMS(L)-II",
        "Принадлежности для насосов": "Принадлежности для насосов SJ",
        "Дозаторы CK": "СК",
        "Автоматика": "Системы автоматизации Aikon",
        "ЩУН": "Щиты управления",
        "Опции на НВ ЭД": "Опции для низковольтных электродвигателей",
    }
    if name == "PD X":
        require(key(first) == "PDX", "Изменился заголовок PD X")
        return {"title": first, "origin": "первая строка раздела"}
    canonical = "WQ" if re.fullmatch("WQ(?:-(?:JY|W|QG|H)|X|D)", name) else alias.get(name, name)
    require(key(canonical) in contents, "Нет описания в оглавлении для " + name)
    return {**contents[key(canonical)], "origin": "содержание PDF"}


def documents(
    pdf: Path, xlsx: Path | None, effective: date, report: dict
) -> tuple[dict[str, Sheet], dict[str, Table]]:
    require(xlsx, "Нельзя подтвердить слияния ячеек без проверенной книги")
    sheets = workbook(xlsx)
    require("Содержание" in sheets, "Нет оглавления XLSX")
    sheets.pop("Содержание")
    with PDF_LOCK, pymupdf.open(pdf) as doc:
        require(
            doc.is_pdf and not doc.is_encrypted and not doc.is_repaired and 2 < len(doc) <= 600,
            "Некорректный PDF",
        )
        bookmarks = doc.get_toc()
        require(bookmarks and bookmarks[0][1].strip() == "Содержание", "Нет оглавления PDF")
        names = [b[1].strip() for b in bookmarks[1:]]
        require(
            len(names) == len(sheets) and set(names) == set(sheets),
            "Разный состав разделов PDF и XLSX",
        )
        contents = _contents(doc[0])
        root = doc.xref_get_key(doc.pdf_catalog(), "StructTreeRoot")[1]
        require(root != "null", "Нет структурной карты PDF")
        tabs = _refs(doc, _refs(doc, int(root.split()[0]))[0])
        require(len(tabs) == len(bookmarks), "Не совпали закладки и таблицы")
        report.update(
            effective=effective.isoformat(),
            pdf_pages=len(doc),
            xlsx_sheets=len(bookmarks),
            sections={},
            pages={},
            differences=[],
            excluded=[],
        )
        report["pages"]["1"] = dict(
            type="содержание",
            section="Содержание",
            models=0,
            variants=0,
            numeric=0,
            on_request=0,
            options=0,
            duplicates=0,
            differences=0,
            excluded=0,
        )
        links = {v.get("page", -1) + 1 for v in doc[0].get_links()}
        with pdfium.PdfDocument(pdf) as physical:
            data = _tagged_text(doc, physical)
        tables = {}
        for i, name in enumerate(names, 1):
            start = bookmarks[i][2]
            end = bookmarks[i + 1][2] - 1 if i + 1 < len(bookmarks) else len(doc)
            require(1 < start <= end <= len(doc), "Пересечение разделов " + name)
            for page in range(start, end + 1):
                body = doc[page - 1].get_text()
                require(
                    "сучетомндс" in "".join(body.lower().split()),
                    f"Не подтверждён НДС на стр. {page}",
                )
                report["pages"][str(page)] = dict(
                    section=name,
                    type="описание",
                    models=0,
                    variants=0,
                    numeric=0,
                    on_request=0,
                    options=0,
                    duplicates=0,
                    differences=0,
                    excluded=0,
                )
            rows = _tables(doc, tabs[i], data)
            require(
                rows and all(start <= p <= end for line in rows for p, _, _ in line),
                "Таблица вне закладки " + name,
            )
            title = _title(name, contents, rows[0][0][1])
            require(
                key(rows[0][0][1]) == key(sheets[name].value(1, 1)),
                "Заголовки PDF и XLSX различаются " + name,
            )
            for cell in rows[:8]:
                for _, fragment, _ in cell:
                    if match := re.search(
                        r"(?:действ\w*\s+с|прайс(?:-лист)?\s+от)\s+(\d\d)\.(\d\d)\.(20\d\d)",
                        fragment,
                        re.I,
                    ):
                        require(
                            date(int(match[3]), int(match[2]), int(match[1])) == effective,
                            "Разные даты прайса и публикации",
                        )
            if name.startswith("NISO"):
                text = " ".join(cell[0][1] for cell in rows[:15])
                require(
                    "SS304/SS316" in text if "нерж." in name else "корпус из чугуна" in text,
                    "Не подтверждён материал NISO",
                )
            if name == "Принадлежности для насосов":
                require("SJ" in rows[0][0][1], "Нет подтверждения принадлежности SJ")
            info = dict(**title, start=start, end=end, linked=start in links, heading=rows[0][0][1])
            if name in LEGENDS:
                images = {v["digest"].hex() for v in doc[start - 1].get_image_info(hashes=True)}
                match = images & LEGENDS[name]
                require(len(match) == 1, "Изменилась схема маркировки " + name)
                info.update(legend_checked=True, legend_digest=match.pop())
            report["sections"][name] = info
            tables[name] = rows
        return sheets, tables
