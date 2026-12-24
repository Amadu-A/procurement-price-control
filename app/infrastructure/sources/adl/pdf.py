# app/infrastructure/sources/adl/pdf.py
"""Геометрия специальных прайсов АДЛ и независимая сверка кодов с ценовыми строками."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from threading import Lock

import pymupdf

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.adl.excel import clean, money
from app.settings import Settings

# PyMuPDF не допускает одновременного чтения в нескольких потоках.
_LOCK = Lock()
type Line = tuple[float, float, str]


def _lines(page: pymupdf.Page) -> tuple[list[Line], list[tuple[float, str]]]:
    rows = []
    sections = []
    for block in page.get_text("dict", flags=0)["blocks"]:
        for line in block["lines"]:
            x, y, right, bottom = line["bbox"]
            t = clean("".join(s["text"] for s in line["spans"]))
            if t:
                rows.append(((x + right) / 2, (y + bottom) / 2, t))
                # В шаблоне АДЛ раздел набран белым в цветной полосе перед таблицей.
                # Полоса может начинаться ниже верхнего поля или повторяться на листе.
                if 110 <= x <= 130 and all(
                    abs(s["size"] - 14) < 0.5 and s["color"] == 0xFFFFFF for s in line["spans"]
                ):
                    sections.append((bottom, t))
    return sorted(rows, key=lambda r: r[1]), sorted(sections)


@dataclass(frozen=True)
class Table:
    top: float
    bottom: float
    kind: str
    code: float
    net: float
    gross: float


def _tables(lines: list[Line], height: float) -> Iterator[Table]:
    starts = [(x, y, t) for x, y, t in lines if t in ("Код", "Цена за метр") and x < 520]
    if not starts:
        content = " ".join(t for _, _, t in lines)
        if not re.search(
            r"СПЕЦИАЛЬНОЕ ПРЕДЛОЖЕНИЕ|^Содержание|Центральный офис АДЛ", content
        ) or re.search(r"без НДС|\d+,\d\d\b|Код товара", content):
            raise ValueError("Нераспознанная страница")
        return
    if sum("Цена" in t and x > 450 for x, _, t in lines) != len(starts) * 2:
        raise ValueError("Пропущена ценовая шапка")
    for idx, (cx, y, t) in enumerate(starts):
        bottom = starts[idx + 1][1] - 5 if idx + 1 < len(starts) else height
        head = [(u, s) for u, v, s in lines if y - 6 <= v < y + 17]
        kind = "normal"
        if t == "Цена за метр":
            kind = "pipe"
            cx = 0
        elif 300 < cx < 380:
            kind = "pump"
        elif any(s == "Артикул" for _, s in head):
            kind = "lot"
        elif cx >= 200:
            raise ValueError("Смещённая колонка кода")
        net, gross = sorted(x for x, s in head if x > 450 and "Цена" in s)
        for col, vat in ((net, "без НДС"), (gross, "с НДС")):
            if vat not in " ".join(s for u, s in head if abs(u - col) < 8):
                raise ValueError(f"Не подтверждён столбец {vat}")
        if kind in {"pump", "lot"} and not any(s == "Кол-во" for _, s in head):
            raise ValueError("Отсутствует колонка количества")
        yield Table(y, bottom, kind, cx, net, gross)


def _line(items: list[Line], x: float, y: float) -> str:
    matches = [t for u, v, t in items if abs(u - x) < 8 and abs(v - y) < 3.8]
    if len(matches) > 1:
        raise ValueError("Неоднозначная ячейка")
    return matches[0] if matches else ""


def _decode(
    table: Table, band: list[Line], words: list[Line], y: float, low: float, high: float, net: str
) -> dict:
    kind = table.kind
    code = (
        "".join(
            clean(t).replace(" ", "")
            for u, v, t in words
            if abs(u - table.code) < 16 and abs(v - y) < 3.8
        )
        if table.code
        else ""
    )
    left, right = {
        "normal": (150, table.net - 24),
        "pump": (110, 320),
        "pipe": (110, 445),
        "lot": (199, 390),
    }[kind]
    desc = " ".join(t for u, v, t in band if low < v < high and left < u < right)
    if kind == "pump" and code and desc.replace(" ", "").endswith(code):
        desc = re.sub(r"\s+" + r"\s*".join(map(re.escape, code)) + r"$", "", desc)
    qty = money(_line(band, 375 if kind == "pump" else 458, y)) if kind in {"pump", "lot"} else None
    unit = {"pipe": "м", "pump": "шт", "lot": "шт"}.get(kind)
    if kind == "normal" and (match := re.match(r"^(\d+)\s*шт\.?\s*!", desc, re.I)):
        qty = Decimal(match[1])
        unit = "шт"
    price = money(_line(band, 416, y)) if kind == "lot" else money(net)
    sku = _line(band, 175, y) if kind == "lot" else ""
    gross = money(_line(band, table.gross, y))
    if not desc or not price or not gross or (kind != "pipe" and not code.isdigit()):
        raise ValueError(f"Не распознана строка y={y:.2f}")
    if kind in {"pump", "lot"} and not qty:
        raise ValueError("Пропущено количество")
    if kind == "lot" and (not sku or abs(price * qty - money(net)) > Decimal("0.01")):
        raise ValueError("Не подтверждена сумма партии или артикул")
    return dict(
        y=round(y, 2),
        kind=kind,
        code=code,
        sku=sku,
        name=desc,
        net=price,
        currency="RUB",
        quantity=qty,
        flow=_line(band, 415, y) if kind == "pump" else None,
        head=_line(band, 461, y) if kind == "pump" else None,
        unit=unit,
        gross_source=gross,
        lot_net=money(net) if kind == "lot" else None,
        status="candidate",
    )


def _block(table: Table, lines: list[Line], words: list[Line]) -> Iterator[dict]:
    band = [(x, y, t) for x, y, t in lines if table.top - 5 <= y < table.bottom]
    anchors = [(y, t) for x, y, t in band if abs(x - table.net) < 8 and money(t) is not None]
    if not anchors:
        raise ValueError("Пустая таблица спеццен")
    # Слова из отдельного представления PDF должны однозначно попасть в строки
    # цен. Так обнаруживается и пропавшая нетто-цена при сохранении кода.
    for x, y, t in words:
        if not table.top + 15 < y < table.bottom or not re.search(r"\d", t):
            continue
        if x > 470 or table.code and abs(x - table.code) < 16:
            if sum(abs(v - y) < 3.8 for v, _ in anchors) != 1:
                raise ValueError(f"Код или цена вне строки y={y:.2f}")
    for i, (y, net) in enumerate(anchors):
        low = (anchors[i - 1][0] + y) / 2 if i else max(table.top + 14, y - 17)
        high = (
            (anchors[i + 1][0] + y) / 2 if i + 1 < len(anchors) else min(table.bottom - 1, y + 17)
        )
        yield _decode(table, band, words, y, low, high, net)


def _page(page: pymupdf.Page) -> Iterator[dict]:
    lines, sections = _lines(page)
    words = [((x + r) / 2, (y + b) / 2, t) for x, y, r, b, t, *_ in page.get_text("words")]
    contacts = [y for _, y, t in words if t == "www.adl.ru" and y > page.rect.height - 30]
    words = [(u, v, t) for u, v, t in words if all(abs(y - v) > 4 for y in contacts)]
    for table in _tables(lines, page.rect.height):
        prior = [(y, title) for y, title in sections if y <= table.top]
        titles = {t for y, t in prior if prior[-1][0] - y < 1}
        section = next(iter(titles)) if len(titles) == 1 else None
        for row in _block(table, lines, words):
            yield dict(page=page.number + 1, pdf_section=section, **row)


def promos(path: Path, settings: Settings | None) -> Iterator[dict]:
    with _LOCK, pymupdf.open(path) as doc:
        if (
            not doc.is_pdf
            or doc.is_encrypted
            or settings
            and len(doc) > settings.price_pdf_max_pages
        ):
            raise SourceFormatError("Недопустимый PDF АДЛ")
        result = []
        for page in doc:
            try:
                result.extend(_page(page))
            except ValueError as exc:
                raise SourceFormatError(
                    f"Ошибка шаблона АДЛ на стр. {page.number + 1} — {exc}"
                ) from exc
    yield from result
