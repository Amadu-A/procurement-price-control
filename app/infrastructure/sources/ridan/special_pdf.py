# app/infrastructure/sources/ridan/special_pdf.py
"""PDF Ридан с векторной сеткой. Привязка строго в пределах своей таблицы."""

import re
from collections import Counter
from datetime import datetime
from pathlib import Path

import pymupdf

from .special_common import Record, clean, result
from .special_heat import floor_row
from .special_ic import ic_row, layout

type Box = tuple[float, float, float, float]


def _strip(text: str | None) -> str:
    value = clean(re.sub(r"(?<=[а-яё])-\n(?=[а-яё])", "", text or ""))
    return value.replace("СО , ppm 2", "CO₂, ppm").replace("(СО ) 2", "(CO₂)")


def _grid(rows: list[list[str]], boxes: list[list[Box | None]]) -> list[list[str]]:
    """Учитываем координаты границ даже при вертикально объединённой цене."""
    xs = sorted({round(box[i], 1) for row in boxes for box in row if box for i in (0, 2)})
    ys = sorted({round(box[i], 1) for row in boxes for box in row if box for i in (1, 3)})
    if len(xs) != len(rows[0]) + 1 or len(ys) != len(rows) + 1:
        raise ValueError("КИПиА — не совпали границы сетки")
    grid = [[_strip(t) for t in r] for r in rows]
    for i, coords in enumerate(boxes):
        for j, box in enumerate(coords):
            if box is None:
                continue
            right = xs.index(round(box[2], 1))
            end = ys.index(round(box[3], 1))
            for y in range(i, end):
                for x in range(j, right):
                    if boxes[y][x] is None:
                        grid[y][x] = grid[i][j]
    return grid


def _spans(pg: pymupdf.Page) -> list[Record]:
    data = pg.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT, sort=True)
    return sorted(
        [
            {
                "x": round(span["origin"][0], 2),
                "y": round(span["origin"][1], 2),
                "text": clean(span["text"]),
                "bold": "Bold" in span["font"],
                "size": span["size"],
            }
            for b in data["blocks"]
            for line in b["lines"]
            for span in line["spans"]
            if clean(span["text"])
        ],
        key=lambda v: (v["y"], v["x"]),
    )


def _context(
    spans: list[Record], tables: list[Box], box: Box, group: str, common: list[str]
) -> tuple[str, list[str], str | None]:
    def overlap(other: Box) -> bool:
        return other[0] < box[2] and other[2] > box[0]

    start = max((b[3] for b in tables if b[3] <= box[1] and overlap(b)), default=0)
    end = min((b[1] for b in tables if b[1] >= box[3] and overlap(b)), default=box[3] + 30)
    side = any(b[1] < box[3] and b[3] > box[1] and not overlap(b) for b in tables)
    above = [
        s
        for s in spans
        if start < s["y"] < box[1] and s["y"] > 60 and (not side or box[0] - 1 <= s["x"] < box[2])
    ]
    headings = [
        s for s in above if s["bold"] and s["size"] >= 8.8 and not s["text"].startswith("•")
    ]
    extras = []
    for s in headings:
        if s["text"].startswith("Выходной сигнал"):
            extras.append(s["text"])
            continue
        if extras or re.match(r"\d+\.|(?:Ремк|К)омплект", s["text"]) or s is headings[0]:
            group = s["text"]
            common = []
            extras = []
        elif s["size"] >= 10 or side:
            group += " " + s["text"]
        else:
            group = s["text"]
    if " CO " in group and any(s["text"] == "2" and s["size"] < 8 for s in above):
        group = group.replace(" CO ", " CO₂ ")
    if headings:
        common = [s["text"] for s in above if s["y"] > headings[-1]["y"] and s["text"] != "•"]
        common.extend(extras)
    notes = [s["text"] for s in spans if box[3] < s["y"] < min(end, box[3] + 20)]
    footnote = clean(" ".join(notes).lstrip("*")) if notes and notes[0].startswith("*") else None
    return group, common, footnote


def _raw(row: list[str], box: Box, k: int, spans: list[Record], price_box: Box | None) -> Record:
    y = next(
        (
            s["y"]
            for s in spans
            if box[0] - 1 <= s["x"] < box[2]
            and box[1] < s["y"] < box[3]
            and row[k].rstrip("*") in s["text"]
        ),
        None,
    )
    return {
        "cells": row,
        "code_bbox": box,
        "price_bbox": price_box,
        "y": y or (box[1] + box[3]) / 2,
    }


def _parse_kit(
    matrix: list[list[str]],
    boxes: list[list[Box | None]],
    spans: list[Record],
    page: int,
    passport: Record,
    group: str,
    common: list[str],
    footnote: str | None,
    rub: bool,
) -> tuple[list[Record], list[Record]]:
    b = layout(matrix, rub)
    passport.update(b, group=group, common=common)
    rows, links = [], []
    for i, line in enumerate(matrix[b["first"] :], b["first"]):
        for k in b["codes"]:
            if not line[k] or line[k] in ("–", "-", "—"):
                continue
            p = b["prices"][b["codes"].index(k)] if len(b["prices"]) > 1 else b["prices"][0]
            box = boxes[i][k]
            if not box:
                raise ValueError(f"Стр. {page} — объединённый код заказа")
            price_box = boxes[i][p]
            if price_box is None:
                price_box = next(
                    (r[p] for r in boxes[:i] if r[p] and r[p][3] >= box[3] - 0.1), None
                )
                if price_box is None:
                    raise ValueError(f"Стр. {page} — границы цены не подтверждены")
            raw = _raw(line, box, k, spans, price_box)
            row, new_links = ic_row(line, b, k, page, i + 1, raw, rub, group, common, footnote)
            rows.append(row)
            links.extend(new_links)
    return rows, links


def _parse_floor(
    grid: list[list[str]],
    boxes: list[list[Box | None]],
    spans: list[Record],
    page: int,
    meta: Record,
    group: str,
    header: list[str],
) -> tuple[list[Record], str]:
    rows = []
    meta["groups"] = []
    for i, line in enumerate(grid):
        if len(line) != 3:
            raise ValueError("Кабельные системы — ожидаются три колонки")
        if line[0] == "КОД ТОВАРА":
            if "руб." not in line[2] or "с НДС" not in line[2]:
                raise ValueError("Изменились условия РРЦ")
            header[:] = line
        elif not line[0] and line[1] and not line[2]:
            group = line[1]
            meta["groups"].append(group)
        elif not header:
            raise ValueError("Не найдена шапка РРЦ")
        else:
            raw = _raw(line, boxes[i][0], 0, spans, boxes[i][2])
            raw["header"] = header.copy()
            rows.append(floor_row(line, group, page, i + 1, raw))
    meta["header"] = header.copy()
    return rows, group


def pdf(key: str, path: Path) -> Record:
    group = ""
    common, header = [], []
    dates = set()
    rows, links, passports = [], [], []
    page_counts = Counter()
    with pymupdf.open(path) as doc:
        if not doc.is_pdf or doc.needs_pass:
            raise ValueError("Не удалось прочитать PDF")
        for pg in doc:
            page = pg.number + 1
            page_counts[page] = 0
            spans = _spans(pg)
            if key == "floor_heat":
                for s in spans:
                    if m := re.search(r"с (\d\d\.\d\d\.\d{4})", s["text"]):
                        dates.add(datetime.strptime(m[1], "%d.%m.%Y").date().isoformat())
            if key == "ic" and not any("НДС" in v["text"] for v in spans):
                continue
            found = pg.find_tables(strategy="lines_strict")
            bounds = [tab.bbox for tab in found.tables]
            for t in found.tables:
                boxes = [line.cells for line in t.rows]
                matrix = _grid(t.extract(), boxes)
                passport = {"page": page, "bbox": t.bbox}
                if key == "floor_heat":
                    section, group = _parse_floor(
                        matrix, boxes, spans, page, passport, group, header
                    )
                else:
                    group, common, note = _context(spans, bounds, t.bbox, group, common)
                    section, components = _parse_kit(
                        matrix, boxes, spans, page, passport, group, common, note, key == "kits"
                    )
                    links.extend(components)
                rows.extend(section)
                page_counts[page] += len(section)
                passports.append({**passport, "rows": len(section)})
            if not page_counts[page]:
                raise ValueError(f"Стр. {page} — отсутствует таблица цен")
    if len(dates) > 1:
        raise ValueError("В PDF разные даты редакции")
    return result(
        "PDF, векторные границы таблиц и координаты текста",
        rows,
        links,
        passports,
        date=next(iter(dates), None),
        pages=len(page_counts),
        page_counts=dict(page_counts),
        date_source="заголовки PDF" if dates else None,
    )
