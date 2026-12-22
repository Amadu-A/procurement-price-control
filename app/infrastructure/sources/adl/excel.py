# app/infrastructure/sources/adl/excel.py
"""Разбор видимых ценовых блоков АДЛ, включая объединённые ячейки и смену валюты."""

import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from zipfile import ZipFile

from lxml import etree
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter, range_boundaries
from openpyxl.worksheet._read_only import ReadOnlyWorksheet

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.santech.parser import SantechParser
from app.settings import Settings

NAMES = {
    "маркировка",
    "обозначение",
    "тип",
    "модель",
    "марка шкафа",
    "наименование товара",
    "наименование",
    "тип редуктора",
}
DELIVERY = {"срок поставки", "наличие на складе"}
SKU = re.compile(r"[A-Z]{2}\d{2}[A-Z0-9]\d+", re.I)
RATE = re.compile(r"(?:1\s*)?у\.?\s*е\.?\s*=\s*курс\s*евро\s*цб\s*\+\s*5\s*%", re.I)


def clean(value: object) -> str:
    return "" if value is None else " ".join(str(value).split())


def money(value: str) -> Decimal | None:
    token = clean(value).replace(" ", "").removesuffix("₽").replace(",", ".")
    return Decimal(token) if re.fullmatch(r"\d+(?:\.\d+)?", token) else None


@dataclass
class Layout:
    hidden: set[int] = field(default_factory=set)
    skipped: set[int] = field(default_factory=set)
    merges: dict[int, dict[int, tuple[int, int]]] = field(default_factory=lambda: defaultdict(dict))
    width: int = 0


def _layout(archive: ZipFile, sheet: ReadOnlyWorksheet, settings: Settings | None) -> Layout:
    """Считаем заполненные ячейки отдельно от границ листа и областей оформления."""
    grid = Layout()
    count = 0
    with archive.open(sheet._worksheet_path) as xml:
        for _, tag in etree.iterparse(
            xml, events=("end",), resolve_entities=False, no_network=True, load_dtd=False
        ):
            name = etree.QName(tag).localname
            if name == "col" and tag.get("hidden") in ("1", "true"):
                grid.hidden.update(range(int(tag.get("min")), min(16384, int(tag.get("max"))) + 1))
            elif name == "row":
                n = int(tag.get("r"))
                if settings and n > settings.upload_max_rows:
                    raise SourceFormatError("Слишком много строк АДЛ")
                if tag.get("hidden") in ("1", "true"):
                    grid.skipped.add(n)
            elif name == "c" and len(tag):
                col = range_boundaries(tag.get("r"))[0]
                grid.width = max(grid.width, col)
                count += 1
                if grid.width > 512 or settings and count > settings.upload_max_cells:
                    raise SourceFormatError("Превышен размер заполненной части листа АДЛ")
            elif name == "mergeCell":
                a, b, last, end = range_boundaries(tag.get("ref"))
                if not all((a, b, last, end)) or last < a or end < b or last > 16384:
                    raise SourceFormatError("Неверное объединение в Excel АДЛ")
                grid.merges[b][a] = (last, end)
            tag.clear()
            if name == "row":
                while tag.getprevious() is not None:
                    del tag.getparent()[0]
    return grid


def _rows(sheet: ReadOnlyWorksheet, grid: Layout) -> Iterator[tuple[int, dict[int, str]]]:
    sheet.reset_dimensions()
    for n, row in enumerate(sheet.iter_rows(max_col=grid.width, values_only=True), 1):
        if n in grid.skipped:
            continue
        cells = {}
        for i, v in enumerate(row, 1):
            t = clean(v)
            if not t or "<<<" in t:
                continue
            if i in grid.hidden:
                # Только якорь объединения с видимым продолжением, например W:Z.
                end = grid.merges.get(n, {}).get(i, (i, n))[0]
                if all(j in grid.hidden for j in range(i, end + 1)):
                    continue
            cells[i] = t
        if cells:
            yield n, cells


@dataclass
class Header:
    labels: dict[int, str]
    ends: dict[int, int]
    price: int
    name: int
    sku: int | None
    currency: str
    subnames: dict[int, str] = field(default_factory=dict)

    @classmethod
    def read(cls, row: dict[int, str], merges: dict[int, tuple[int, int]]) -> "Header":
        (price,) = (i for i, v in row.items() if "без ндс" in v.lower())
        (name,) = (i for i, v in row.items() if v.lower() in NAMES)
        codes = [i for i, v in row.items() if v.lower() == "артикул"]
        if len(codes) > 1:
            raise SourceFormatError("Несколько колонок артикулов АДЛ")
        sku = codes[0] if codes else None
        currency = row[price].lower()
        if "руб" in currency or "₽" in currency:
            kind = "RUB"
        elif re.search(r"у[. ]*е", currency):
            kind = "ADL_UE"
        else:
            raise SourceFormatError(f"Неизвестная валюта АДЛ — {currency}")
        return cls(row.copy(), {i: merges.get(i, (i, 0))[0] for i in row}, price, name, sku, kind)

    def label(self, i: int) -> str:
        return next(
            (self.labels[j] for j in sorted(self.labels, reverse=True) if j <= i <= self.ends[j]),
            "",
        )

    def split(self, row: dict[int, str], merges: dict[int, tuple[int, int]]) -> None:
        parents = {i: self.label(i) for i in row}
        name_end = self.ends[self.name]
        for i, v in row.items():
            if not parents[i]:
                raise SourceFormatError("Подзаголовок вне шапки АДЛ")
            if self.name <= i <= name_end:
                self.subnames[i] = v
            self.labels[i] = f"{parents[i]} {v}"
            self.ends[i] = merges.get(i, (i, 0))[0]

    def product(self, cells: dict[int, str]) -> str:
        if self.subnames:
            return " / ".join(
                f"{label} {cells[i]}"
                for i, label in self.subnames.items()
                if cells.get(i) not in (None, "-", "—")
            )
        return cells.get(self.name, "")


def _attributes(fields: dict[str, list[str]], header: Header, group: str) -> dict[str, str]:
    attributes = {}
    for col, (label, value) in fields.items():
        if not label or label.lower() in DELIVERY | NAMES | {"артикул"} or value in {"—", "-"}:
            continue
        if any(col == get_column_letter(i) for i in header.subnames):
            continue
        key = re.sub(r"(?<=\w)- (?=\w)", "", label)
        if re.fullmatch(r"(?:PN|DN)(?:,? \(?(?:мм|бар|bar)\)?)?", key, re.I):
            key = key[:2].upper()
        if key in attributes and attributes[key] != value:
            # Не заменяем второе явное свойство с тем же заголовком.
            if header.labels.get(header.name) == label:
                continue
            key = f"{key} ({col})"
        attributes[key] = value
    if header.labels[header.name].lower() == "марка шкафа":
        if group:
            attributes["Схема управления"] = group
        if m := re.search(r"(\d+)\s+насос(?:а|ов)?\b", group, re.I):
            attributes["Количество насосов"] = m[1]
    if m := re.search(r"\b\d\s*[хx×]\s*\d{3}(?:[-–]\d{3})?\s*В\b", group, re.I):
        attributes.setdefault("Напряжение питания", m[0])
    if m := re.search(r"\bIP\s*\d{2}\b", group, re.I):
        attributes.setdefault("Степень защиты", m[0])
    return attributes


def _display(name: str, attributes: dict[str, str]) -> str:
    parts = [name]
    for label, v in attributes.items():
        if label in ("DN", "PN") and re.fullmatch(r"\d+", v):
            if not re.search(rf"{label}\s*0*{v}\b", name, re.I):
                parts.append(label + v)
        elif "мощность" in label.lower():
            parts.append(v + " кВт" if "кВт" in label and "кВт" not in v else v)
        elif "внешний диаметр" in label:
            parts.append("Ø" + v + " мм")
        elif label.startswith("Номинальный ток"):
            parts.append(v + " А" if ", А" in label and "А" not in v else v)
        elif (
            label
            in (
                "Материал",
                "Материал корпуса",
                "Степень защиты",
                "Напряжение питания",
                "Рнастр., (бар)",
            )
            and v not in name
        ):
            parts.append(v if "Рнастр" not in label else "настройка " + v + " бар")
        elif label == "Количество насосов":
            parts.append("насосов — " + v)
    return ", ".join(dict.fromkeys(parts))


def _product(
    header: Header,
    n: int,
    raw: dict[int, str],
    active: dict[int, tuple[int, str, int]],
    group: str,
    heading: str,
) -> dict:
    price = header.price
    end = header.ends[price]
    actual = [i for i in raw if price <= i <= end]
    if len(actual) > 1:
        raise SourceFormatError(f"Несколько значений в ценовой области строки {n}")
    col = actual[0] if actual else price
    inherited = {i: entry for i, entry in active.items() if i not in raw and not price <= i <= end}
    cells = {i: entry[1] for i, entry in inherited.items()} | raw
    sku = cells.get(header.sku, "") if header.sku else ""
    if sku in ("-", "—", "–"):
        sku = ""
    name = header.product(cells)
    if not name:
        raise SourceFormatError(f"Не подтверждено название в строке {n}")
    val = raw.get(col, "")
    amount = money(val)
    status = (
        "priced"
        if amount and amount > 0
        else "request"
        if "запрос" in val.lower()
        else "empty"
        if not val
        else "review"
    )
    fields = {
        get_column_letter(i): [header.label(i), t] for i, t in sorted(cells.items()) if i != col
    }
    attributes = _attributes(fields, header, group)
    item_display = _display(name, attributes)
    delivery = next((v for k, v in fields.values() if k.lower() in DELIVERY), "")
    skip = ""
    if not sku and re.search(r"см\..*аксессуар", delivery, re.I):
        skip = "Ссылка на вкладку аксессуаров"
    if val.lower() == "бесплатно":
        skip = "Бесплатная опция"
    return dict(
        row=n,
        sku=sku,
        group=[group] if group else [],
        name=name,
        price_cell=get_column_letter(col) + str(n),
        net=amount,
        raw_price=val,
        currency=header.currency,
        status=status,
        fields=fields,
        inherited={get_column_letter(i): v[2] for i, v in inherited.items()},
        item_display=item_display,
        display=f"{heading} {item_display}" if heading else item_display,
        attributes=attributes,
        unit="шт",
        delivery=delivery,
        skip=skip,
        price_header=header.labels[price],
    )


def _rate(values: list[str]) -> str:
    rules = {v for v in values if re.search(r"у\.?\s*е\.?\s*=", v, re.I)}
    return next(iter(rules)) if len(rules) == 1 and RATE.fullmatch(next(iter(rules))) else ""


_SERVICE = re.compile(
    r"^(?:[*№]|примечани\w*\b|информаци\w*\b|внимание\b|цены\b|"
    r"цена\b|прайс[- ]лист\b|содержание\b|итого\b|срок поставки\b|"
    r"таблица подбора\b|https?://|при необходимости\b|в маркировке\b)",
    re.I,
)


def _continues(previous: str, value: str) -> bool:
    """Разрыв одного заголовка между объединёнными строками, без родительского раздела."""
    return (
        previous.endswith((",", "–", "—"))
        or bool(re.search(r"\d$", previous) and re.match(r"мм\b", value, re.I))
        or bool(re.search(r"чугун$", previous, re.I) and re.match(r"GG[G]?[- ]?\d", value, re.I))
    )


def _currency_switch(old: Header, new: Header) -> bool:
    """Внутри одного блока АДЛ повторяет ту же шапку с другой валютой."""
    return (
        old.currency != new.currency
        and old.ends == new.ends
        and old.price == new.price
        and all(new.labels.get(k) == v for k, v in old.labels.items() if k != old.price)
    )


def _sheet(sheet: ReadOnlyWorksheet, grid: Layout, book_formula: str) -> Iterator[dict]:
    # group остаётся исходной категорией для атрибутов и ключей прежних публикаций.
    group = heading = ""
    heading_row = 0
    pending = False
    active = {}
    header = None
    items = []
    rules = []
    # Контрольный набор собирается до разбора и включает цифровые коды.
    coded = {}
    price_rows = set()
    for n, raw in _rows(sheet, grid):
        merges = grid.merges.get(n, {})
        for i, v in raw.items():
            if (not header or header.sku == i) and (
                SKU.fullmatch(v) or re.fullmatch(r"\d{2,3}\s?\d{3}", v)
            ):
                coded[n] = v
        note = len(raw) == 1 and _SERVICE.search(next(iter(raw.values())))
        if not note and any("без ндс" in v.lower() for v in raw.values()):
            try:
                new_header = Header.read(raw, merges)
            except ValueError as exc:
                raise SourceFormatError(
                    f"Неизвестная шапка АДЛ — {sheet.title}, строка {n}"
                ) from exc
            if not pending and not (
                header
                and items
                and items[-1]["row"] == n - 1
                and _currency_switch(header, new_header)
            ):
                heading = ""
            pending = False
            header = new_header
            active = {}
            continue
        if any(v.lower() == "артикул" for v in raw.values()):
            raise SourceFormatError(f"Пропала цена АДЛ — {sheet.title}, строка {n}")
        if header and any(
            header.price <= i <= header.ends[header.price] and money(v) is not None
            for i, v in raw.items()
        ):
            price_rows.add(n)
        if len(raw) == 1 and n not in coded:
            i, v = next(iter(raw.items()))
            if re.search(r"у\.?\s*е\.?\s*=", v, re.I):
                rules.append(v)
            elif n in price_rows:
                raise SourceFormatError(f"Цена без товара — {sheet.title}, строка {n}")
            elif i == 1:
                group = v
                if not note and v.casefold() not in NAMES | DELIVERY:
                    join = heading_row == n - 1 and heading and _continues(heading, v)
                    heading = f"{heading} {v}" if join else v
                    heading_row = n
                    pending = True
            continue
        if header is None:
            raise SourceFormatError(f"Данные до заголовка АДЛ — {sheet.title}, строка {n}")
        if (
            header.sku
            and header.sku not in raw
            and header.price not in raw
            and n not in coded
            and n not in price_rows
        ):
            header.split(raw, merges)
            continue
        active = {i: v for i, v in active.items() if v[0] >= n}
        for i, (_, end) in merges.items():
            if i in raw and end > n:
                active[i] = (end, raw[i], n)
        items.append(_product(header, n, raw, active, group, heading))
        pending = False
    if (
        not items
        or coded.items() - {(x["row"], x["sku"]) for x in items}
        or price_rows - {x["row"] for x in items if x["net"] is not None}
    ):
        raise SourceFormatError(f"Не подтверждено покрытие листа АДЛ — {sheet.title}")
    formula = _rate(rules) if rules else book_formula
    for x in items:
        rule = formula if x["currency"] == "ADL_UE" else ""
        yield dict(
            sheet=sheet.title,
            formula=rule,
            formula_scope=("лист" if rules else "книга") if rule else "",
            **x,
        )


def excel(path: Path, settings: Settings | None) -> Iterator[dict]:
    if settings:
        SantechParser(settings).validate_zip(path)
    with path.open("rb") as stream, ZipFile(path) as archive:
        book = load_workbook(stream, read_only=True, data_only=True, keep_links=False)
        try:
            if settings and len(book.worksheets) > settings.upload_max_sheets:
                raise SourceFormatError("Превышен лимит листов АДЛ")
            visible = [s for s in book if s.sheet_state == "visible"]
            contents = [s for s in visible if clean(s.title).lower() == "содержание"]
            formula = _rate(
                [
                    v
                    for s in contents
                    for _, raw in _rows(s, _layout(archive, s, settings))
                    for v in raw.values()
                ]
            )
            for sheet in visible:
                if sheet not in contents:
                    yield from _sheet(sheet, _layout(archive, sheet, settings), formula)
        finally:
            book.close()
