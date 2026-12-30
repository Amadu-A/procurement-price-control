# app/infrastructure/sources/ridan/cold_pdf.py
"""Сетки таблиц компрессоров и принадлежностей. Базовая линия цен задаёт вариант заказа."""

import re
from bisect import bisect_right
from collections import defaultdict
from datetime import date
from pathlib import Path

import pymupdf

from .cold_base import Record, clean, fact, money


def _cover_date(cover: str) -> str | None:
    months = (
        "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
    )
    if m := re.search(r"лист\s+(20\d\d)\s+действует с (\d{1,2}) (\w+)", clean(cover), re.I):
        year, day, month = m.groups()
        if month.lower() in months:
            return date(int(year), months.index(month.lower()) + 1, int(day)).isoformat()
    return None


class _Grid:
    """Разделяем склеенные фрагменты PDF по центрам глифов, без разрезания кодов по маске."""

    def __init__(self, page: pymupdf.Page, y: float):
        paths = [item["rect"] for item in page.get_drawings()]
        self.verticals = [r for r in paths if r.width < 0.5 and r.height > 1]
        self.x = sorted({round(r.x0, 1) for r in self.verticals if r.y0 <= y <= r.y1})
        horizontal = [r for r in paths if r.height < 0.5 and r.width > 1]
        self.bands = []
        self.columns: list[dict[float, str]] = []
        if len(self.x) not in (6, 9, 10, 12):
            raise ValueError(f"Изменилась сетка на стр. {page.number + 1}: {self.x}")
        for a, b in zip(self.x, self.x[1:], strict=False):
            self.bands.append(
                sorted({round(r.y0, 1) for r in horizontal if r.x0 < (a + b) / 2 < r.x1})
            )
            self.columns.append(defaultdict(str))
        self.spans = []
        for block in page.get_text("rawdict", flags=0)["blocks"]:
            for line in block["lines"]:
                for s in line["spans"]:
                    x0, y0 = s["origin"]
                    baseline = round(y0, 1)
                    self.spans.append((baseline, x0, clean("".join(c["c"] for c in s["chars"]))))
                    for c in s["chars"]:
                        left, _, right, _ = c["bbox"]
                        pos = bisect_right(self.x, (left + right) / 2) - 1
                        if 0 <= pos < len(self.columns):
                            self.columns[pos][baseline] += c["c"]
        self.spans.sort()
        self.page = page.number + 1
        self.top, self.bottom = self.band(-1, y)
        self.header = self.cells(y)
        if "без" not in self.header[-2].lower() or "22%" not in self.header[-1].replace(" ", ""):
            raise ValueError(f"Неизвестная шапка цен, стр. {self.page}: {self.header}")

    def band(self, idx: int, y: float) -> tuple[float, float]:
        lines = self.bands[idx]
        i = bisect_right(lines, y)
        if not i or i == len(lines):
            raise ValueError(f"Не определены границы строки {self.page}, {y}")
        return lines[i - 1], lines[i]

    def cells(self, y: float) -> list[str]:
        values = []
        for i, col in enumerate(self.columns):
            top, bottom = self.band(i, y)
            # У поршневых линия иногда доходит лишь до колонки массы.
            # Все числовые колонки слева привязаны к той же полосе, что и код.
            if len(self.columns) in (8, 9):
                top, bottom = self.band(-3, y)
            values.append(clean(" ".join(v for k, v in sorted(col.items()) if top < k <= bottom)))
        return values

    def prices(self, end: float) -> list[float]:
        found = sorted(y for y, v in self.columns[-1].items() if self.bottom < y < end and money(v))
        for y, v in self.columns[-2].items():
            if self.bottom < y < end and money(v) and not any(abs(ry - y) < 3 for ry in found):
                raise ValueError(f"Нет цены с НДС на стр. {self.page}, y={y}")
        return found


def _context(grid: _Grid, after: float, common: Record) -> Record:
    """Текущая подгруппа может сменить питание, назначение или поколение на той же странице."""
    lines = [s for y, _, s in grid.spans if after < y < grid.top and s and not s.isdigit()]
    if not common:
        common["title"] = clean(" ".join(s for y, _, s in grid.spans if y < 75))
        common["currency"] = next((s for _, _, s in grid.spans if "Евро ЦБ" in s), "")
    joined = " ".join(lines)
    if "Комплект поставки" in joined:
        common["kit"] = (
            re.split(
                r"Опции:|\* 1 у|Компрессоры для |Напряжение питания",
                joined.split("Комплект поставки", 1)[1],
            )[0]
            .removeprefix(" компрессоров:")
            .strip()
        )
    if "Опции:" in joined:
        common["options"] = joined.split("Опции:", 1)[1].split("* 1 у")[0].strip()
    for line in lines:
        if line.startswith("Тип "):
            common["series"] = line
        elif line.startswith("Хладагенты:"):
            common["media"] = line.split(":", 1)[1].strip()
        elif line.startswith(("Компрессоры для ", "Спиральные компрессоры с впрыском")):
            common["use"] = line
        elif "Напряжение питания:" in line:
            common["power"] = line.split("Напряжение питания:", 1)[1].strip()
    return dict(common)


def _group_params(context: Record, source: str) -> list[Record]:
    params = [fact("Назначение", context.get("use", context["title"]), source)]
    for key, label in (
        ("kit", "Комплект поставки"),
        ("power", "Напряжение питания"),
        ("options", "Опции"),
    ):
        if context.get(key):
            params.append(fact(label, context[key], source))
    series = context.get("series", "")
    if series:
        params.append(fact("Серия", series.split(",")[0].removeprefix("Тип "), source))
        if m := re.search(r"(\w+ поколение)", series):
            params.append(fact("Поколение", m[1], source))
    for mode in ("с переменной частотой вращения", "с регулируемой производительностью"):
        if mode in context["title"]:
            params.append(fact("Регулирование", mode, source))
    media = context.get("media") or ", ".join(re.findall(r"\bR\d+\w*", series))
    if media:
        params.append(fact("Хладагент", media, source))
    return params


def _machine(grid: _Grid, cells: list[str], ctx: Record, source: str) -> Record:
    scroll = len(cells) == 11
    order, pack = (-4, cells[-3]) if scroll else (-3, None)
    code = cells[order]
    model = cells[0]
    params = _group_params(ctx, f"стр. {grid.page}, группа, y={grid.top}")
    title = (
        "Спиральный компрессор"
        if scroll
        else clean(ctx["title"])
        .replace("компрессоры", "компрессор")
        .replace("ые поршневые", "ый поршневой")
    )
    name = f"{title} Ридан {model}"
    first = 1
    last = order - 3
    if scroll:
        name += f", {cells[1].lower()}, {cells[-5].lower()} упаковка {pack} шт."
        params.extend(
            [
                fact("Исполнение патрубков", cells[1], source),
                fact("Тип упаковки", cells[-5], source),
                fact("Количество в упаковке", pack, source, "шт"),
            ]
        )
        first = 2
        last -= 1
        if not pack or not pack.isdecimal() or not cells[-5]:
            raise ValueError(f"Не распознана упаковка {source}")
    for idx in range(first, len(cells) + last):
        if cells[idx]:
            condition = grid.header[idx].partition("кВт")[-1].lstrip("., ")
            params.append(
                fact(f"Холодопроизводительность ({condition})", cells[idx], source, "кВт")
            )
    volume = "Рабочий объём" if scroll else f"Объёмная производительность ({grid.header[last]})"
    params.extend(
        [
            fact(volume, cells[last], source, "см³/об" if scroll else "м³/ч"),
            fact("Заправка маслом", cells[last + 1], source, "л"),
            fact("Масса нетто", cells[last + 2], source, "кг"),
        ]
    )
    if not (model and code) or " " in code:
        raise ValueError(f"Не распознан код или тип компрессора {source}")
    return dict(
        code=code,
        model=model,
        original=model,
        name=f"{name}, {code}",
        pack=pack,
        params=[p for p in params if p["value"]],
        group=" / ".join(ctx[k] for k in ("title", "series", "use") if ctx.get(k)),
    )


def _accessory(grid: _Grid, cells: list[str], source: str, group: str) -> Record:
    code, description, application = cells[:3]
    if not code or not description or " " in code:
        raise ValueError(f"Не распознан код принадлежности {source}")
    params = [fact("Применимость", application, source)] if application else []
    for name, pattern, unit in (
        ("Мощность", r"(\d+)\s*Вт", "Вт"),
        ("Напряжение питания", r"(\d+)\s*В\b", "В"),
    ):
        if match := re.search(pattern, description):
            params.append(fact(name, match[1], source, unit))
    return dict(
        code=code,
        model=None,
        name=f"{description}, {code}",
        original=description,
        group=group,
        params=params,
    )


def _page(page: pymupdf.Page, anchors: list[float], rows: list[Record]) -> list[Record]:
    common = {}
    after = 0.0
    tables = []
    for k, y in enumerate(anchors):
        grid = _Grid(page, y)
        context = _context(grid, after, common)
        end = anchors[k + 1] if k + 1 < len(anchors) else page.rect.height
        prices = grid.prices(end)
        if not prices:
            raise ValueError(f"Нет цен на стр. {grid.page}")
        group = context["title"]
        after = grid.bottom
        for baseline in prices:
            top, bottom = grid.band(-1, baseline)
            cells = grid.cells(baseline)
            source = f"стр. {grid.page}, y={baseline}"
            if len(cells) == 5:
                sections = [s for a, x, s in grid.spans if after < a < top and x < grid.x[1] and s]
                if sections:
                    group = f"{context['title']} / {' '.join(sections)}"
                row = _accessory(grid, cells, source, group)
            else:
                row = _machine(grid, cells, context, source)
            net, gross = map(money, cells[-2:])
            if not (net and gross):
                raise ValueError(f"Неполная пара цен {source}")
            order_column = {5: 0, 11: -4}.get(len(cells), -3)
            code_baseline = next(
                (
                    y
                    for y, value in grid.columns[order_column].items()
                    if top < y < bottom and clean(value) == row["code"]
                ),
                None,
            )
            raw = dict(
                header=grid.header,
                context=context,
                values=cells,
                y=baseline,
                code_y=code_baseline,
                top=top,
                bottom=bottom,
                columns=grid.x,
            )
            # Хладагент режима из шапки и паспортные хладагенты группы имеют разные роли.
            media = next((p["value"] for p in row["params"] if p["name"] == "Хладагент"), "")
            for param in row["params"]:
                if media and param["name"].startswith("Холодопроизводительность"):
                    designation = re.search(r"\bR\d+\w*", param["name"])
                    if designation and designation[0].replace("С", "C") not in media.split(", "):
                        raw.setdefault("review", []).append(
                            f"В заголовке группы {media}, в режиме производительности {designation[0]}"
                        )
            rows.append(
                dict(
                    **row,
                    net=net,
                    gross=gross,
                    page=grid.page,
                    cell=source,
                    raw=raw,
                    status="numeric",
                )
            )
            after = bottom
        tables.append(dict(header=grid.header, columns=grid.x, context=context, rows=len(prices)))
    return tables


def compressors(path: Path) -> Record:
    rows = []
    pages = []
    codes = defaultdict(list)
    with pymupdf.open(path) as doc:
        issued = _cover_date(doc[0].get_text())
        for page in doc:
            anchors = sorted((r.y0 + r.y1) / 2 for r in page.search_for("Код заказа"))
            if not anchors:
                if pages and pages[-1].get("tables"):
                    raise ValueError(f"Не найдена таблица заказа, стр. {page.number + 1}")
                pages.append(dict(page=page.number + 1, reason="Обложка или обозначения"))
                continue
            pages.append(dict(page=page.number + 1, tables=_page(page, anchors, rows)))
    for row in rows:
        codes[row["code"]].append(row)
    ambiguous = []
    for code, variants in codes.items():
        if len({(r["model"], r.get("pack")) for r in variants}) > 1:
            ambiguous.append(code)
            for row in variants:
                row.update(variant=f"{row['model']} / {row.get('pack')}", ambiguous_code=True)
                row["raw"]["warning"] = (
                    "Код соответствует нескольким моделям или вариантам поставки"
                )
    review = sorted({(r["page"], note) for r in rows for note in r["raw"].get("review", [])})
    return dict(
        rows=rows,
        links=[],
        date=issued,
        report=dict(pages=pages, ambiguous=ambiguous, review=review),
    )
