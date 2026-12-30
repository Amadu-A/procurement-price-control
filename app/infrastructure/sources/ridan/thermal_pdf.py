# app/infrastructure/sources/ridan/thermal_pdf.py
"""Печатный RP.HE. Нумерацию и цены определяем по самой странице, независимо от Excel."""

import re
from bisect import bisect_left
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from statistics import median
from typing import NamedTuple

import pymupdf

_NUMBER = re.compile(r"\d[\d ]*(?:,\d+)?")
_SECTION = re.compile(r"^(\d+(?:\.\d+)*)\.?\s+(.+)$")
_EDITION = re.compile(r"Редакция от (\d\d\.\d\d\.\d{4})")


class Span(NamedTuple):
    text: str
    x: float
    right: float
    y: float
    font: str
    size: float

    @property
    def middle(self) -> float:
        return (self.x + self.right) / 2


def _spans(page: pymupdf.Page) -> tuple[list[Span], int]:
    data = page.get_text("dict", flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES)
    seen = set()
    parts, removed = [], 0
    for block in data["blocks"]:
        for line in block.get("lines", ()):
            for s in line["spans"]:
                key = s["text"], s["bbox"]
                text = " ".join(s["text"].split())
                if not text:
                    continue
                if key in seen:
                    removed += 1
                    continue
                seen.add(key)
                x, _, right, _ = s["bbox"]
                parts.append(Span(text, x, right, s["origin"][1], s["font"], s["size"]))
    return sorted(parts, key=lambda a: (round(a.y, 1), a.x)), removed


def _join(parts: list[Span]) -> str:
    """Склейка переносов с сохранением индексов, дефисов обозначений и интервалов."""
    text, right = "", None
    lines = []
    for span in parts:
        # У строки с верхней сноской и нижним индексом разброс базовых линий до 4 пт.
        if not lines or span.y > lines[-1][0].y + 4.25:
            lines.append([])
        lines[-1].append(span)
    for line in lines:
        for i, span in enumerate(sorted(line, key=lambda a: a.x)):
            if not i and re.search("[а-яё]{2}-$", text) and re.match("[а-яё]", span.text):
                text = text[:-1]
            elif i and span.x - right <= 0.6:
                pass
            elif text and not text.endswith("-"):
                text += " "
            text += span.text
            right = span.right
    return text


def _section(title: str) -> tuple[str, str] | None:
    match = _SECTION.match(" ".join(title.split()))
    return match.groups() if match else None


class Grid:
    """Локальная сетка, включая вертикально объединённые ячейки."""

    def __init__(self, page: pymupdf.Page, parts: list[Span]):
        lines = [obj["rect"] for obj in page.get_drawings()]
        self.vertical = [r for r in lines if r.width < 0.7 and r.height > 2]
        self.horizontal = [r for r in lines if r.height < 0.7 and r.width > 2]
        self.parts = parts
        self.ys = [a.y for a in parts]
        self.by_x = {}

    def columns(self, y: float) -> list[float]:
        return sorted({round(r.x0, 1) for r in self.vertical if r.y0 < y - 2 < r.y1})

    def bounds(self, x: float, y: float) -> tuple[float, float]:
        if x not in self.by_x:
            self.by_x[x] = sorted({r.y0 for r in self.horizontal if r.x0 < x < r.x1})
        borders = self.by_x[x]
        i = bisect_left(borders, y - 2)
        return (borders[i - 1] if i else y - 9, borders[i] if i < len(borders) else y + 5)

    def contents(self, left: float, right: float, top: float, bottom: float) -> list[Span]:
        a, b = bisect_left(self.ys, top + 1), bisect_left(self.ys, bottom + 1)
        return [s for s in self.parts[a:b] if left <= s.middle < right]

    def values(self, columns: list[float], y: float) -> list[str]:
        return [
            _join(self.contents(left, right, *self.bounds((left + right) / 2, y)))
            for left, right in zip(columns, columns[1:], strict=False)
        ]


def _series(parts: list[Span], page: int) -> list[dict]:
    result = []
    labels = [a for a in parts if a.x < 330]
    for item in parts:
        if item.font.endswith("Regular") and 330 <= item.middle < 425:
            matches = [s for s in parts if s.middle >= 425 and abs(s.y - item.y) < 1]
            if matches:
                result.append(
                    dict(
                        kind="series",
                        from_code=item.text,
                        to_code=_join(matches),
                        page=page,
                        comment=min(labels, key=lambda a: abs(a.y - item.y)).text,
                        y=round(item.y, 1),
                        from_brand="Danfoss",
                        to_brand="Ридан",
                    )
                )
    return result


def _prices(grid: Grid) -> list[dict]:
    rows = []
    for amount in grid.parts:
        if amount.middle < 465 or amount.middle >= 525 or not _NUMBER.fullmatch(amount.text):
            continue
        y = amount.y
        borders = grid.columns(y)
        if len(borders) < 5 or not borders[-3] <= amount.middle < borders[-2]:
            continue
        top, bottom = grid.bounds(amount.middle, y)
        gross = grid.contents(*borders[-2:], top, bottom)
        if len(gross) != 1 or not _NUMBER.fullmatch(gross[0].text):
            continue
        codes = sorted(
            (v for v in grid.contents(40, 155, top, bottom) if v.font.endswith("-Bold")),
            key=lambda a: a.x,
        )
        if not codes:
            continue
        left = bisect_left(borders, codes[0].middle)
        columns = [borders[left - 1] if left else 40, *borders[left:]]
        cells = grid.values(columns[:-2], y)
        code = cells.pop(0).strip(" *")
        status = [
            a.text
            for a in grid.contents(borders[-1], 571, top, bottom)
            if a.font == "MoonPhase" and a.text in ("1", "2", "3")
        ]
        rows.append(
            dict(
                code=code,
                y=round(y, 1),
                net=amount.text.replace(" ", "").replace(",", "."),
                gross=gross[0].text.replace(" ", "").replace(",", "."),
                status=status[0] if status else None,
                printed=[amount.text, gross[0].text],
                values=cells,
                top=round(top, 2),
                bottom=round(bottom, 2),
            )
        )
    return rows


def _requests(grid: Grid) -> list[dict]:
    rows = []
    if not any(a.text.lower() == "по запросу" for a in grid.parts):
        return rows
    for item in grid.parts:
        if not 135 < item.middle < 215 or not any(a.isdigit() for a in item.text):
            continue
        bounds = grid.columns(item.y)
        if len(bounds) < 8:
            continue
        model, area, maximum, dn, discount, net, gross = grid.values(bounds[-8:], item.y)
        if net.lower() != "по запросу" or gross.lower() != "по запросу":
            continue
        rows.append(
            dict(
                model=model,
                plate_m2=area,
                max_m2=maximum,
                dn=dn,
                y=round(item.y, 1),
                code=None,
                net=None,
                gross=None,
                status=None,
                values=[model, area, maximum, dn, discount],
            )
        )
    return rows


def _headings(parts: list[Span], bookmarks: list[tuple]) -> list[tuple[float, list[str]]]:
    headings = []
    for title, path in bookmarks:
        pair = _section(title)
        if not pair:
            continue
        matches = [
            s
            for s in parts
            if 39 < s.x < 55
            and s.y > 80
            and s.size >= 9
            and (section := _section(s.text))
            and section[0] == pair[0]
        ]
        if matches:
            headings.append((matches[0].y, path))
        elif not headings:
            headings.append((0, path))
    return sorted(headings)


def _describe(
    grid: Grid,
    rows: list[dict],
    headings: list,
    path: list[str],
    printed: int | None,
    page: int,
    tables: list[dict],
) -> list[str]:
    last_y = 80
    group = ""
    headers_for_row = tables[-1]["headers"] if tables else []
    for row in rows:
        y = row["y"]
        for pos, current in headings:
            if last_y <= pos < y or (last_y == 80 and pos == 0):
                path = current
                group = ""
        headers = [s for s in grid.parts if last_y < s.y < y and s.text == "с НДС"]
        if headers:
            h = headers[-1].y
            keys = [s for s in grid.parts if last_y < s.y < h + 8 and s.text == "Кодовый"]
            if keys:
                top, bottom = grid.bounds(keys[-1].middle, keys[-1].y)
                starts = [r.y0 for r in grid.vertical if r.y0 < keys[-1].y - 2 < r.y1]
                top = max(top, median(starts) if starts else keys[-1].y - 21, 80)
                columns = [40, *grid.columns(h)]
                tables.append(
                    dict(
                        page=page,
                        y=round(h, 1),
                        path=path,
                        columns=columns,
                        headers=[
                            _join(
                                [
                                    s
                                    for s in grid.contents(a, b, top, bottom)
                                    if s.size <= 9 and not _section(s.text)
                                ]
                            )
                            for a, b in zip(columns, columns[1:], strict=False)
                        ],
                    )
                )
                headers_for_row = tables[-1]["headers"]
            group = ""
        candidates = [
            s
            for s in grid.parts
            if max(last_y, headers[-1].y if headers else 80) < s.y < row.get("top", y - 6)
            and s.font.endswith("-Bold")
            and 43 < s.x < 110
            and s.size <= 9
            and len(s.text) > 4
            and not _section(s.text)
            and (s.x < 50 or s.right > 170)
        ]
        if candidates:
            top, bottom = grid.bounds(candidates[-1].x + 3, candidates[-1].y)
            group = _join(
                [
                    s
                    for s in grid.contents(40, 565, top, bottom)
                    if s.font.endswith("-Bold") and s.size <= 9
                ]
            )
        labels = [t for t in headers_for_row if t]
        if "Кодовый номер" in labels:
            i = labels.index("Кодовый номер") + 1
            row["headers"] = labels[i : i + len(row["values"])]
        row.update(path=path, printed_page=printed, group=group, page=page)
        last_y = row.get("bottom", y + 4)
    return path


def parse_pdf(pdf: Path) -> dict:
    pages, tables, rows, links = [], [], [], []
    titles, outline = {}, defaultdict(list)
    dates, legend = set(), {}
    with pymupdf.open(pdf) as doc:
        for _, title, page in doc.get_toc():
            if pair := _section(title):
                key = tuple(pair[0].split("."))
                titles[key] = pair[1]
                path = [titles[key[:i]] for i in range(1, len(key) + 1) if key[:i] in titles]
                outline[page].append((title, path))
        path = []
        previous_table = False
        for number, page in enumerate(doc, 1):
            parts, overlaps = _spans(page)
            dates.update(match[1] for s in parts if (match := _EDITION.search(s.text)))
            printed = next((int(s.text) for s in parts if s.y > 808 and s.text.isdigit()), None)
            meta = dict(
                page=number,
                printed_page=printed,
                overlays=overlaps,
                bookmarks=[title for title, _ in outline[number]],
            )
            pages.append(meta)
            if any("условные обозначения наличия" in s.text for s in parts):
                for i, item in enumerate(parts[:-1]):
                    if item.font == "MoonPhase" and item.text in ("1", "2", "3"):
                        legend[item.text] = parts[i + 1].text.strip(" –;.")
                meta["legend"] = legend
            if any("соответствия обозначения серий" in a.text for a in parts):
                links.extend(_series(parts, number))
            table = any(a.text == "с НДС" for a in parts)
            if table or previous_table:
                grid = Grid(page, parts)
                current = sorted([*_prices(grid), *_requests(grid)], key=lambda row: row["y"])
                headings = _headings(parts, outline[number])
                path = _describe(grid, current, headings, path, printed, number, tables)
                meta["rows"] = len(current)
                rows.extend(current)
            previous_table = table
    if len(dates) != 1 or set(legend) != {"1", "2", "3"} or not rows:
        raise ValueError("RP.HE — проверьте редакцию PDF, таблицы и легенду MoonPhase")
    date = datetime.strptime(dates.pop(), "%d.%m.%Y").date().isoformat()
    return dict(rows=rows, links=links, date=date, legend=legend, pages=pages, tables=tables)
