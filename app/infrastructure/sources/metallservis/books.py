# app/infrastructure/sources/metallservis/books.py
"""Печатный московский прайс МЕТАЛЛСЕРВИС в Excel BIFF."""

import re
from datetime import datetime
from decimal import Decimal
from io import StringIO
from math import gcd
from struct import error as BinaryError
from zoneinfo import ZoneInfo

import xlrd
from xlrd.compdoc import CompDocError

_STAMP = re.compile(r"Прайс[-‐‑– ]лист от (\d\d\.\d\d\.\d{4} \d{1,2}:\d\d)", re.I)
_CONTINUED = re.compile(r"\s*\(продолжение\)$", re.I)
_AMOUNT = re.compile(r"(?:[0-9]+|[0-9]{1,3}(?: [0-9]{3})+)(?:[.,][0-9]+)?")
_MOSCOW = ZoneInfo("Europe/Moscow")


def _text(value: object) -> str:
    if isinstance(value, float):
        return format(value, ".15g")
    if len(str(value)) > 32767:
        raise ValueError("Превышена длина значения ячейки")
    return " ".join(str(value).split())


def _price(value: str, address: str) -> str | None:
    if not value:
        return None
    if not _AMOUNT.fullmatch(value):
        raise ValueError(f"{address} — не распознана цена")
    return format(Decimal(value.replace(" ", "").replace(",", ".")), "f")


def _label(value: str) -> str:
    return re.sub(r"[.\s]", "", value).casefold()


def _pages(sheet, starts: set[tuple[int, int]]) -> list[int]:
    """При потере разрывов проверяем ритм повторяющихся левых шапок по разделителям."""
    breaks = sorted({r for r, _, _ in sheet.horizontal_page_breaks if 0 < r < sheet.nrows})
    if breaks:
        return breaks

    def blank(r: int) -> bool:
        return not any(sheet.row_values(r))

    titles = {r for r, col in starts if col == 0}
    marked = set()
    for r in titles:
        if _CONTINUED.search(_text(sheet.cell_value(r, 0))):
            marked.add(r - 1 if blank(r - 1) else r)
    if marked:
        period = gcd(*marked)
        if period < 3:
            raise ValueError("Не удалось восстановить разрывы страниц по продолжениям")
        for r in range(period, sheet.nrows, period):
            if r in marked or (blank(r) and blank(r - 1)):
                marked.add(r)
            else:
                raise ValueError(f"A{r + 1} — не подтверждён разрыв печатной страницы")
        return sorted(marked)
    # Когда страница начинается новой группой, внутри вертикального объединения
    # до двух физических строк могут оказаться пустыми. Проверяем весь разделитель.
    return sorted(r - 1 for r in titles if r > 6 and all(blank(i) for i in range(r - 3, r)))


def _records(sheet, start: int, breaks: list[int]):
    limits = [0, *breaks, sheet.nrows]
    for page, end in enumerate(limits[1:], 1):
        for col in (0, 5):
            for r in range(max(limits[page - 1], start), end):
                row = sheet.row_slice(r, col, col + 4)
                address = f"{chr(65 + col)}{r + 1}"
                if any(
                    c.ctype
                    not in {
                        xlrd.XL_CELL_EMPTY,
                        xlrd.XL_CELL_TEXT,
                        xlrd.XL_CELL_NUMBER,
                        xlrd.XL_CELL_BLANK,
                    }
                    for c in row
                ):
                    raise ValueError(f"{address} — недопустимый тип данных в прайсе")
                values = [_text(c.value) for c in row]
                if any(values):
                    yield page, r, col, address, values, row


def _layout(sheet, settings):
    cells = sheet.nrows * sheet.ncols
    if not (9 <= sheet.ncols <= 512) or sheet.nrows < 7:
        raise ValueError("Не найдена двухколоночная форма прайса")
    if settings and (cells > settings.upload_max_cells or sheet.nrows > settings.upload_max_rows):
        raise ValueError("Превышен лимит строк или ячеек XLS")
    raw = sheet.cell_value(2, 5)
    stamp = _STAMP.fullmatch(_text(raw))
    if not stamp:
        raise ValueError("F3 — отсутствует время московской редакции")
    instant = datetime.strptime(stamp[1], "%d.%m.%Y %H:%M").replace(tzinfo=_MOSCOW)
    start = 4 if _text(sheet.cell_value(3, 0)) else 6
    catalog = _text(sheet.cell_value(start - 1, 0))
    if not catalog:
        raise ValueError("Нет названия каталога в A4 или A6")
    starts = {
        (r, c) for r, _, c, end in sheet.merged_cells if r >= start and end - c == 4 and c in (0, 5)
    }
    for r in range(start, sheet.nrows):
        if _text(sheet.cell_value(r, 4)) or any(_text(v) for v in sheet.row_values(r, 9)):
            raise ValueError(f"Строка {r + 1} — данные за пределами двух таблиц")
    return start, catalog, instant, raw, starts


def _parse(sheet, settings=None) -> dict:
    start, catalog, instant, raw, starts = _layout(sheet, settings)
    breaks = _pages(sheet, starts)
    rows = []
    groups = set()
    headers = 0
    group = group_address = block = ""
    header = []
    title_raw = ""
    header_raw = []
    populated = True
    previous = None
    title_page = 0
    repeat_header = False
    expected_header = None
    for page, r, col, address, values, cells_raw in _records(sheet, start, breaks):
        primary, secondary, unit, amount = values
        if (r, col) in starts:
            title = _CONTINUED.sub("", primary)
            # Печать может оставить само название или название и шапку внизу
            # правой полосы. Слева следующей страницы издатель их повторяет.
            carried = (
                not populated
                and page == title_page + 1
                and col == 0
                and group_address.startswith("F")
                and title == group
                and bool(_CONTINUED.search(primary))
            )
            if (not populated and not carried) or not primary or any(values[1:]):
                raise ValueError(f"{address} — нарушены границы группы")
            if not title or (_CONTINUED.search(primary) and title != group):
                raise ValueError(f"{address} — продолжение без исходной группы")
            repeat_header = carried and not block
            expected_header = header if carried and block else None
            title_page = page
            if title != group:
                previous = None
            group, group_address, block = title, address, ""
            title_raw = cells_raw[0].value
            groups.add(group)
            populated = False
            continue
        if _label(unit) == "едизм" or _label(amount) == "цена":
            if (
                (_label(unit), _label(amount)) != ("едизм", "цена")
                or not group
                or (expected_header is not None and values[:2] != expected_header)
                or (block and not populated and not (repeat_header and header == values[:2]))
            ):
                raise ValueError(f"{address} — не распознана шапка цен")
            expected_header = None
            if block:
                repeat_header = False
            header = values[:2]
            header_raw = [c.value for c in cells_raw]
            headers += 1
            block = address
            populated = False
            continue
        if not block:
            raise ValueError(f"{address} — строка без группы и шапки")
        tokens = [v.strip() for v in secondary.split(";") if v.strip()]
        if secondary and not (primary or unit or amount):
            if not previous or not tokens or _label(header[1]) != _label(previous["header"][1]):
                raise ValueError(f"{chr(66 + col)}{r + 1} — неясное продолжение параметра")
            previous["continued"].append([f"{chr(66 + col)}{r + 1}", secondary])
            previous["raw"]["continued"].append(cells_raw[1].value)
            previous["tokens"].extend(tokens)
        else:
            if not unit:
                raise ValueError(f"{address} — не распознана единица цены")
            price_address = f"{chr(68 + col)}{r + 1}"
            previous = dict(
                address=address,
                block=block,
                group=group,
                group_address=group_address,
                sheet=sheet.name,
                page=page,
                side="left" if col == 0 else "right",
                header=header,
                primary=primary,
                secondary=secondary,
                unit=unit,
                price=_price(amount, price_address),
                price_address=price_address,
                price_raw=cells_raw[3].value,
                raw=dict(
                    group=title_raw,
                    header=header_raw,
                    row=[c.value for c in cells_raw],
                    continued=[],
                ),
                display=f"{group} {primary}".strip(),
                tokens=tokens,
                continued=[],
            )
            rows.append(previous)
        populated = True
    if not rows or not populated or not any(r["price"] is not None for r in rows):
        raise ValueError("Нет ценовых строк или оборвана последняя таблица")
    return dict(
        catalog=catalog,
        stamp=instant.isoformat(),
        stamp_raw=raw,
        sheet=sheet.name,
        physical_rows=sheet.nrows,
        cells=sheet.nrows * sheet.ncols,
        breaks=breaks,
        groups=len(groups),
        headers=headers,
        rows=rows,
    )


def parse_book(filename: str, data: bytes, *, settings=None) -> dict:
    """Читает исходный XLS до преобразования, пока сохранены разрывы страниц."""
    if settings and len(data) > settings.upload_max_bytes:
        raise ValueError(f"{filename} — превышен лимит размера XLS")
    if not data.startswith(bytes.fromhex("D0CF11E0A1B11AE1")):
        raise ValueError(f"{filename} — нужен XLS в формате OLE")
    try:
        book = xlrd.open_workbook(
            file_contents=data, formatting_info=True, on_demand=True, logfile=StringIO()
        )
        try:
            if book.nsheets != 1 or (settings and book.nsheets > settings.upload_max_sheets):
                raise ValueError("Ожидается один лист московского прайса")
            return _parse(book.sheet_by_index(0), settings)
        finally:
            book.release_resources()
    except ValueError as exc:
        raise ValueError(f"{filename} — {exc}") from exc
    except (
        xlrd.XLRDError,
        CompDocError,
        BinaryError,
        IndexError,
        KeyError,
        AssertionError,
        RecursionError,
        OverflowError,
        TypeError,
    ) as exc:
        raise ValueError(f"{filename} — повреждена книга XLS") from exc
