# app/infrastructure/sources/pdf_prices.py
"""Извлечение таблиц PDF по линиям или координатам слов, включая страницы-сканы."""

import csv
import math
import subprocess
from bisect import bisect_right
from io import BytesIO, StringIO
from threading import Lock

import pdfplumber
import pypdfium2 as pdfium
from pdfminer.pdfexceptions import PDFException

from app.application.source_ports import SourceFormatError
from app.domain.xlsx_profile import PRICE_FIELDS, header_key
from app.infrastructure.sources.santech.rules import dates
from app.infrastructure.sources.xlsx_structure import ALIASES

# PDFium требует последовательного доступа внутри одного процесса.
PDF_LOCK = Lock()


def scan_words(pdf_page) -> list[dict]:
    width, height = pdf_page.get_size()
    if min(width, height) <= 0:
        raise SourceFormatError("Некорректный размер страницы PDF")
    scale = min(3, math.sqrt(7_000_000 / (width * height)), 5000 / max(width, height))
    bitmap = pdf_page.render(scale=scale)
    try:
        buffer = BytesIO()
        bitmap.to_pil().save(buffer, format="PNG")
    finally:
        bitmap.close()
    try:
        result = subprocess.run(
            ["tesseract", "stdin", "stdout", "-l", "rus+eng", "--psm", "6", "tsv"],
            input=buffer.getvalue(),
            capture_output=True,
            check=True,
            timeout=25,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise SourceFormatError("Не удалось распознать скан PDF с помощью OCR") from error
    words = []
    for token in csv.DictReader(
        StringIO(result.stdout.decode("utf-8")), delimiter="\t", quoting=csv.QUOTE_NONE
    ):
        text = (token.get("text") or "").strip()
        if not text or token["level"] != "5":
            continue
        x, y, w, h = (int(token[k]) / scale for k in ("left", "top", "width", "height"))
        words.append(
            dict(text=text, x0=x, x1=x + w, top=y, bottom=y + h, confidence=float(token["conf"]))
        )
    return words


def lines_of(words):
    line = []
    center = 0
    for word in sorted(words, key=lambda w: (w["top"] + w["bottom"]) / 2):
        middle = (word["top"] + word["bottom"]) / 2
        if line and middle - center > max(3, (word["bottom"] - word["top"]) * 0.55):
            yield sorted(line, key=lambda w: w["x0"])
            line = []
        if not line:
            center = middle
        line.append(word)
    if line:
        yield sorted(line, key=lambda w: w["x0"])


def columns(line, labels):
    groups = []
    for word in line:
        if not groups or word["x0"] - groups[-1][-1]["x1"] > 8:
            groups.append([])
        groups[-1].append(word)
    headings = [" ".join(w["text"] for w in group) for group in groups]
    fields = [labels.get(header_key(h)) for h in headings]
    if "name" in fields and PRICE_FIELDS.intersection(fields):
        return [g[0]["x0"] - 5 for g in groups], fields, headings
    return None


def positioned_rows(words, labels, layout):
    rows = []
    data_lines = 0
    for line in lines_of(words):
        if found := columns(line, labels):
            starts, fields, headings = found
            layout = starts, fields
            rows.append(headings)
            continue
        text = " ".join(word["text"] for word in line)
        if layout is None:
            if dates(text):
                rows.append([text])
            continue
        starts, fields = layout
        values = [""] * len(starts)
        for word in line:
            col = max(0, bisect_right(starts, word["x0"]) - 1)
            if fields[col] in PRICE_FIELDS and word.get("confidence", 100) < 65:
                raise SourceFormatError("OCR не смог уверенно распознать цену в PDF")
            values[col] = (values[col] + " " + word["text"]).strip()
        if sum(bool(v) for v in values) >= 2:
            data_lines += 1
            rows.append(values)
    if not data_lines:
        raise SourceFormatError("В PDF не удалось определить строки и колонки товарной таблицы")
    return rows, layout


def pdf_rows(path, settings, config, checkpoint):
    labels = {**ALIASES, **{header_key(v): k for k, v in config.get("columns", {}).items()}}
    layout = None
    try:
        with PDF_LOCK, pdfium.PdfDocument(path) as raster, pdfplumber.open(path) as pdf:
            if len(raster) > settings.price_pdf_max_pages:
                raise SourceFormatError("Превышен лимит страниц PDF")
            for number, page in enumerate(pdf.pages, 1):
                checkpoint(number, len(raster))
                if len(page.chars) > 120_000 or len(page.edges) > 12000:
                    raise SourceFormatError("Слишком сложная разметка страницы PDF")
                tables = page.find_tables() if page.edges else []
                if tables:
                    top = min(t.bbox[1] for t in tables)
                    if top > page.bbox[1]:
                        title = (
                            page.crop(
                                (page.bbox[0], page.bbox[1], page.bbox[2], top)
                            ).extract_text()
                            or ""
                        )
                        if dates(title):
                            yield [title]
                    for table in tables:
                        yield from table.extract()
                else:
                    words = page.extract_words()
                    if len(words) < 3 and page.images:
                        image_page = raster[number - 1]
                        try:
                            words = scan_words(image_page)
                        finally:
                            image_page.close()
                    rows, layout = positioned_rows(words, labels, layout)
                    yield from rows
                page.close()
    except (pdfium.PdfiumError, PDFException, OverflowError) as error:
        raise SourceFormatError("Не удалось прочитать таблицы PDF") from error
