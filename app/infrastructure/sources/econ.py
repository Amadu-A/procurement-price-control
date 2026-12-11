# app/infrastructure/sources/econ.py
"""Чтение оригинальных таблиц ЭКОН с геометрией объединённых ячеек и заголовками."""

import re
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path

import pdfplumber
from pdfminer.pdfexceptions import PDFException

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.infrastructure.sources.econ_facts import (
    ARTICLE,
    SERIES_CODES,
    Group,
    characteristics,
    flat,
)
from app.infrastructure.sources.generic import product_row
from app.infrastructure.sources.pdf_prices import lines_of
from app.infrastructure.sources.price_formats import inspect_document
from app.infrastructure.sources.santech.rules import dates, prices
from app.settings import Settings

VERSION = "econ-pdf-v1"


def outside_lines(page, boxes):
    def outside(word):
        x = (word["x0"] + word["x1"]) / 2
        y = (word["top"] + word["bottom"]) / 2
        return not any(
            left <= x <= right and top <= y <= bottom for left, top, right, bottom in boxes
        )

    return [
        (line[0]["top"], " ".join(word["text"] for word in line))
        for line in lines_of([w for w in page.extract_words() if outside(w)])
    ]


def table_header(text: str) -> tuple[str, str]:
    header = re.sub(r"\s", "", text).lower()
    if not all(
        w in header
        for w in ("артикул", "серия", "присоеди", "материал", "pn", "dn", "цена", "сндс")
    ):
        raise SourceFormatError("Не распознана шапка товарной таблицы ЭКОН")
    eur = "€" in header or "eur" in header
    rub = "₽" in header or "руб" in header or "rub" in header
    if eur == rub:
        raise SourceFormatError("Валюта товарной таблицы ЭКОН не определена однозначно")
    for token, field in (
        ("ячейки", "Размер ячейки"),
        ("макс", "Максимальный перепад давления"),
        ("поседлу", "Тип уплотнения"),
        ("примечани", "Примечание"),
    ):
        if token in header:
            return ("EUR" if eur else "RUB"), field
    raise SourceFormatError("Не определено назначение шестой колонки ЭКОН")


def table_rows(table, extracted) -> Iterator[tuple[int, list[str]]]:
    """Наследует значение только до физической нижней границы той же ячейки."""
    spans = [None] * 8
    for i, (row, boxes) in enumerate(zip(extracted[1:], table.rows[1:], strict=True), 2):
        if len(row) != 8:
            raise SourceFormatError(f"Изменилась ширина строки {i} таблицы ЭКОН")
        first = flat(row[0] or "")
        if not any(row) or first.lower().startswith("примечание") and not any(row[1:]):
            continue
        if "артикул" in first.lower() and "цена" in " ".join(filter(None, row)).lower():
            continue
        if not ARTICLE.fullmatch(first) or not boxes.cells[0] or not row[-1]:
            raise SourceFormatError(f"Нераспознанная товарная строка ЭКОН {i}: {first[:90]}")
        y = (boxes.cells[0][1] + boxes.cells[0][3]) / 2
        values = []
        for j, (value, box) in enumerate(zip(row, boxes.cells, strict=True)):
            if box is not None:
                spans[j] = (box[1], box[3], value or "")
            span = spans[j]
            if not span or not span[0] <= y < span[1]:
                raise SourceFormatError(f"{first}: нарушены границы ячейки {j + 1}")
            values.append(span[2])
        yield i, values


def parse_econ(
    path: Path, source: dict, checkpoint: Callable, settings: Settings
) -> SourcePriceList:
    if path.stat().st_size > settings.upload_max_bytes:
        raise SourceFormatError("Слишком большой файл ЭКОН")
    inspect_document(path, "pdf", settings.price_pdf_max_pages)
    rows, groups, issues = [], [], []
    keys, days, categories, series_codes = set(), set(), set(), set()
    heading = ""
    page_count = table_count = 0
    filename = source.get("filename") or path.name
    try:
        with pdfplumber.open(path) as book:
            for page_count, page in enumerate(book.pages, 1):
                checkpoint(len(rows), None)
                tables = sorted(page.find_tables(), key=lambda table: table.bbox[1])
                lines = outside_lines(page, [t.bbox for t in tables])
                if any(ARTICLE.match(line.split()[0]) for _, line in lines):
                    raise SourceFormatError(
                        f"Страница {page_count}: артикул вне распознанной таблицы"
                    )
                previous_bottom = 0
                on_page = 0
                for table in tables:
                    extracted = table.extract()
                    if not any(any(r) for r in extracted):
                        continue
                    if len(extracted[0]) != 8:
                        raise SourceFormatError(
                            f"Страница {page_count}: неизвестная структура таблицы"
                        )
                    context = [line for y, line in lines if previous_bottom <= y < table.bbox[1]]
                    if on_page == 0:
                        days.update(d for line in context for d in dates(line))
                    if page_count == 1 and not on_page:
                        if not any(re.search(r"прайс[\s-]*лист", line, re.I) for line in context):
                            raise SourceFormatError("Отсутствует заголовок прайс-листа ЭКОН")
                        heading = next(
                            (line for line in context if "класс герметичности" in line.lower()), ""
                        )
                    previous_bottom = table.bbox[3]
                    on_page += 1
                    table_count += 1
                    sheet = f"Стр. {page_count} · Таблица {on_page}"
                    try:
                        header = " ".join(filter(None, extracted[0]))
                        currency, column = table_header(header)
                        group = Group.read(context, heading)
                        series_codes.add(group.code)
                        if (
                            len(series_codes) > 1
                            or source.get("code") in SERIES_CODES
                            and group.code != source["code"]
                        ):
                            raise SourceFormatError(
                                "Документ не соответствует выбранной серии ЭКОН"
                            )
                        if len(days) != 1:
                            raise SourceFormatError("Дата прайса не определена однозначно")
                        day = next(iter(days))
                        if group.category not in categories:
                            categories.add(group.category)
                            groups.append(
                                dict(
                                    kind="category",
                                    sheet=sheet,
                                    row=1,
                                    level=1,
                                    path=[group.category],
                                    codes=[None],
                                )
                            )
                        start = len(rows)
                        for n, cells in table_rows(table, extracted):
                            code = flat(cells[0])
                            if code in keys:
                                raise SourceFormatError(f"Повтор полного артикула {code}")
                            keys.add(code)
                            amount, status = prices(cells[7])
                            if status != "numeric":
                                raise SourceFormatError(f"{code}: неизвестная цена")
                            name, series, params, warnings = characteristics(
                                group, cells, column, filename
                            )
                            raw = dict(
                                name=name,
                                article=code,
                                mpn=code,
                                series=series,
                                brand="ЭКОН",
                                unit="шт",
                                currency=currency,
                                vat_mode="included",
                                price_with_vat=amount,
                                listed_price=amount,
                            )
                            item = product_row(raw, {}, sheet, n)
                            item["source_key"] = code
                            item["values"]["category_path"] = [group.category]
                            item["raw"].update(
                                param=params,
                                diagnostics=warnings,
                                source_terms={"price_date": day.isoformat()},
                                pdf=dict(
                                    page=page_count,
                                    table=on_page,
                                    row=n,
                                    header=header,
                                    group=group.title,
                                    description=group.description,
                                    heading=heading,
                                    cells=cells,
                                ),
                            )
                            issues.extend(dict(sheet=sheet, row=n, **issue) for issue in warnings)
                            rows.append(item)
                            if (
                                len(rows) > settings.upload_max_rows
                                or len(rows) * 8 > settings.upload_max_cells
                            ):
                                raise SourceFormatError("Превышен лимит размера таблиц ЭКОН")
                        if len(rows) == start:
                            raise SourceFormatError("Товарная таблица пуста")
                    except SourceFormatError as error:
                        raise SourceFormatError(f"{sheet}: {error}") from error
                if not on_page:
                    raise SourceFormatError(
                        f"Страница {page_count}: товарные таблицы ЭКОН не найдены"
                    )
                page.close()
    except (PDFException, OSError) as error:
        raise SourceFormatError("Не удалось прочитать оригинальный PDF ЭКОН") from error
    if not rows or len(days) != 1:
        raise SourceFormatError("Не определены дата или товарные строки прайса ЭКОН")
    checkpoint(len(rows), len(rows))
    counts = dict(
        file_format="pdf",
        pages=page_count,
        tables=table_count,
        product_rows=len(rows),
        priced_rows=len(rows),
        unique_items=len(keys),
        repeat_rows=0,
        categorized_rows=len(rows),
        categories=len(categories),
        max_category_depth=1,
        category_levels={"1": len(categories)},
        currencies=dict(Counter(r["values"]["currency"] for r in rows)),
        errors=0,
        warnings=len(issues),
    )
    return SourcePriceList(next(iter(days)), rows, groups, counts, issues, VERSION)
