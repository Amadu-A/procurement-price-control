# app/infrastructure/sources/xlsx_structure.py
"""Ограниченное чтение XML-структуры листов и распознавание объединённой шапки."""

import posixpath
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, field
from zipfile import ZipFile

from lxml import etree
from openpyxl.utils.cell import column_index_from_string, coordinate_from_string, range_boundaries
from openpyxl.worksheet._read_only import ReadOnlyWorksheet

from app.application.source_ports import SourceFormatError
from app.domain.xlsx_profile import PRICE_FIELDS, TARIFF_FIELDS, header_key
from app.infrastructure.sources.santech.rules import HEADER_ALIASES
from app.settings import Settings

HEADER_ROWS = 128
MAX_COLUMNS = 512
_TAG = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_ADDITIONAL = {
    "item_code": (
        "Код",
        "Код товара",
        "Код номенклатуры",
        "Код позиции",
        "Код для заказа",
        "Item Code",
        "Product Code",
    ),
    "name": ("Номенклатура", "Товар", "Название товара", "Наименование продукции", "Product Name"),
    "article": ("Артикул товара", "Арт.", "Артикул поставщика", "Supplier Article"),
    "mpn": ("Заводской артикул", "Part Number", "Manufacturer Part Number"),
    "sku": ("Код SKU", "Stock Keeping Unit"),
    "brand": ("Марка (бренд)", "Trademark"),
    "manufacturer": ("Завод-изготовитель", "Фирма-производитель", "Manufacturer"),
    "unit": ("Ед.", "Единица", "Unit", "UOM"),
    "model": ("Model",),
    "series": ("Series",),
    "technical_characteristics": ("Specifications", "Размер/количество"),
    "listed_price": (
        "Продажная цена МСК, руб",
        "Продажная цена",
        "Цена",
        "Цена за единицу",
        "Стоимость единицы",
        "Price",
        "Unit Price",
    ),
    "price_with_vat": ("Стоимость с НДС", "Цена включая НДС", "Цены с НДС", "Price incl VAT"),
    "price_without_vat": (
        "Стоимость без НДС",
        "Цена исключая НДС",
        "Цены без НДС",
        "Price excl VAT",
    ),
    "retail_price": ("Розничная цена", "Цена розница", "Розница", "РРЦ", "Retail Price"),
    "wholesale_price": ("Оптовая цена", "Цена опт", "Опт", "Wholesale Price"),
    "purchase_price": ("Закупочная цена", "Цена закупки", "Purchase Price"),
    "category": ("Категория", "Товарная группа", "Группа товаров", "Category"),
    "subcategory": ("Подкатегория", "Подгруппа", "Subcategory"),
    "category_level": ("Уровень категории", "Category Level"),
    "pack_quantity": ("Количество в упаковке", "Кол-во в упаковке", "Pack Quantity"),
    "minimum_order_quantity": ("Минимальная партия", "Минимальный заказ", "MOQ"),
    "order_increment": ("Кратность заказа", "Order Increment"),
    "available_quantity": ("Остаток", "В наличии", "Количество на складе", "Наличие", "Stock"),
    "currency": ("Валюта", "Currency"),
    "vat_mode": ("Режим НДС", "VAT Mode"),
    "vat_rate": ("Ставка НДС", "VAT Rate"),
    "price_unit": ("Единица цены", "Price Unit"),
    "price_quantity": ("Количество для цены", "Price Quantity"),
    "lead_time_days": ("Срок поставки, дни",),
    "info_url": ("Посмотреть на сайте", "Ссылка на товар", "Product URL"),
}
ALIASES = {
    header_key(label): field
    for catalogue in (HEADER_ALIASES, _ADDITIONAL)
    for field, labels in catalogue.items()
    for label in labels
}
# Описание без товарного контекста остаётся информационным полем.
_DESCRIPTION = {"описание", "description"}
_HEADER_CONTEXT = {"цены", "цена", "стоимость", "price", "prices", "без ндс", "с ндс"}


@dataclass(frozen=True, slots=True)
class Merge:
    left: int
    top: int
    right: int
    bottom: int


@dataclass(frozen=True, slots=True)
class SheetStructure:
    rows: int
    width: int
    merges: list[Merge]
    hyperlinks: dict[str, str] = field(default_factory=dict)
    outlines: dict[int, int] = field(default_factory=dict)
    hidden_rows: set[int] = field(default_factory=set)


@dataclass(frozen=True, slots=True)
class Header:
    first: int
    last: int
    fields: dict[str, int]
    original_rows: tuple[tuple[str, ...], ...]


def structure(
    archive: ZipFile,
    sheet: ReadOnlyWorksheet,
    settings: Settings,
    checkpoint: Callable[[int, int | None], None],
    *,
    outlines: bool = False,
) -> SheetStructure:
    """Читает действительные координаты, даже если декларация dimension неверна."""
    rows, width = 0, 0
    merges: list[Merge] = []
    hyperlinks = {}
    levels = {}
    hidden = set()
    ids = {}
    directory, filename = posixpath.split(sheet._worksheet_path)
    rel_path = posixpath.join(directory, "_rels", filename + ".rels")
    if rel_path in archive.namelist():
        with archive.open(rel_path) as rels:
            for _, rel in etree.iterparse(
                rels, events=("end",), no_network=True, load_dtd=False, resolve_entities=False
            ):
                if (rel.get("Type") or "").endswith("/hyperlink") and rel.get(
                    "TargetMode"
                ) == "External":
                    ids[rel.get("Id")] = rel.get("Target")
                rel.clear()
    with archive.open(sheet._worksheet_path) as stream:
        for _, element in etree.iterparse(
            stream,
            events=("end",),
            no_network=True,
            load_dtd=False,
            resolve_entities=False,
        ):
            if element.tag == _TAG + "c" and (reference := element.get("r")):
                column, row = coordinate_from_string(reference)
                width = max(width, column_index_from_string(column))
                rows = max(rows, row)
            elif element.tag == _TAG + "row" and element.get("r"):
                rows = max(rows, int(element.get("r")))
                if element.get("hidden") in {"1", "true"}:
                    hidden.add(int(element.get("r")))
                if outlines and element.get("outlineLevel"):
                    levels[int(element.get("r"))] = int(element.get("outlineLevel"))
                if rows % 512 == 0:
                    checkpoint(0, None)
            elif element.tag == _TAG + "hyperlink":
                rid = element.get(
                    "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
                )
                if rid in ids and (ref := element.get("ref")) and ":" not in ref:
                    hyperlinks[ref] = ids[rid]
            elif element.tag == _TAG + "mergeCell":
                bounds = range_boundaries(element.get("ref", ""))
                if not all(bounds) or bounds[0] > bounds[2] or bounds[1] > bounds[3]:
                    raise SourceFormatError("Некорректная объединённая область Excel")
                merges.append(Merge(*bounds))
                width = max(width, bounds[2])
                rows = max(rows, bounds[3])
                if len(merges) > min(200_000, settings.upload_max_cells):
                    raise SourceFormatError("Превышен лимит объединённых областей Excel")
            if (
                rows > settings.upload_max_rows + HEADER_ROWS
                or width > MAX_COLUMNS
                or rows * width > settings.upload_max_cells
            ):
                raise SourceFormatError("Превышен лимит строк или ячеек Excel")
            element.clear()
            parent = element.getparent()
            if parent is not None:
                while element.getprevious() is not None:
                    del parent[0]
    return SheetStructure(rows, width, merges, hyperlinks, levels, hidden)


def resolve(parts: list[str], explicit: dict[str, str]) -> str | None:
    logical = " ".join(parts)
    overrides = {explicit[part] for part in [logical, *parts] if part in explicit}
    if overrides:
        if len(overrides) != 1:
            raise SourceFormatError("Противоречащие явные настройки заголовка")
        return overrides.pop()
    for index in range(len(parts) - 1):
        field = ALIASES.get(" ".join(parts[index:]))
        if field:
            return field
    known = {ALIASES[p] for p in parts if p in ALIASES}
    tariffs = known & TARIFF_FIELDS
    if len(tariffs) == 1 and known <= PRICE_FIELDS:
        return tariffs.pop()
    if "listed_price" in known and len(known) > 1 and known <= PRICE_FIELDS:
        known.remove("listed_price")
    if len(known) == 1:
        return known.pop()
    if known:
        raise SourceFormatError("Неоднозначное значение многоуровневого заголовка")
    if parts and parts[-1] in _DESCRIPTION:
        return "_description"
    return None


def match_header(
    grid: list[list[str]],
    first: int,
    last: int,
    explicit: dict[str, str],
    positions: dict[int, tuple[str, str]] | None = None,
) -> dict[str, int]:
    assigned: dict[str, int] = {}
    duplicates = set()
    for column, stack in enumerate(zip(*grid[first - 1 : last], strict=True)):
        parts = list(dict.fromkeys(part for part in stack if part))
        if positions and column in positions:
            field, expected = positions[column]
            if expected not in (*parts, " ".join(parts)):
                if first == last and not any(header_key(v) in ALIASES for v in grid[first - 1]):
                    return {}
                raise SourceFormatError("Заголовок не соответствует настроенной позиции колонки")
        else:
            field = resolve(parts, explicit)
        if field:
            if field in assigned:
                duplicates.add(field)
            assigned[field] = column
    name_from_description = (
        "name" not in assigned
        and "_description" in assigned
        and (assigned.keys() & {"item_code", "article", "mpn", "sku", "ens_number", "jde_number"})
    )
    if name_from_description:
        assigned["name"] = assigned["_description"]
    assigned.pop("_description", None)
    if "name" not in assigned or not assigned.keys() & PRICE_FIELDS:
        return {}
    if duplicates - {"_description"} or (name_from_description and "_description" in duplicates):
        raise SourceFormatError("В прайсе есть неоднозначные заголовки")
    return assigned


def header_grid(raw: list[list[str]], merges: list[Merge]) -> list[list[str]]:
    grid = [row.copy() for row in raw]
    for merge in merges:
        if merge.top > len(raw):
            continue
        anchor = raw[merge.top - 1][merge.left - 1]
        if not anchor:
            continue
        for col in range(merge.left - 1, merge.right):
            if col != merge.left - 1 and not (
                merge.top == merge.bottom < len(raw) and raw[merge.top][col]
            ):
                continue
            for index in range(merge.top - 1, min(merge.bottom, len(raw))):
                grid[index][col] = grid[index][col] or anchor
    return grid


def find_header(
    raw: list[list[str]],
    merges: list[Merge],
    config: dict,
) -> Header | None:
    grid = header_grid(raw, merges)
    columns = config.get("columns", {})
    positions = {
        column_index_from_string(letter) - 1: (field, header_key(columns[field]))
        for field, letter in config.get("column_positions", {}).items()
    }
    explicit = {
        header_key(label): field
        for field, label in columns.items()
        if field not in config.get("column_positions", {})
    }
    token_set = ALIASES.keys() | explicit.keys() | _DESCRIPTION | _HEADER_CONTEXT

    def header_tokens(n: int) -> set[str]:
        return {token for token in raw[n - 1] if token}

    starts = [config["header_row"]] if config.get("header_row") else range(1, len(raw) + 1)
    for first in starts:
        if first > len(raw):
            break
        fixed = config.get("header_end_row")
        if fixed is not None and fixed > len(raw):
            return None
        tokens = header_tokens(first)
        if not fixed and not (tokens & token_set):
            continue
        last = fixed or first
        if fixed is None:
            last = max(
                (
                    min(merge.bottom, len(raw))
                    for merge in merges
                    if merge.top == first and raw[first - 1][merge.left - 1] in token_set
                ),
                default=first,
            )
            while last < min(first + 2, len(raw)):
                following = header_tokens(last + 1)
                if not following or not following <= token_set:
                    break
                last += 1
        fields = match_header(grid, first, last, explicit, positions)
        if fields and any(field not in fields for field, _ in positions.values()):
            raise SourceFormatError("Настроенная позиция колонки находится за пределами шапки")
        if fields:
            return Header(first, last, fields, tuple(tuple(row) for row in raw[first - 1 : last]))
    return None


class ColumnMerges:
    """Индекс вертикальных объединений только для выбранных колонок категорий."""

    def __init__(self, merges: list[Merge], columns: list[int], header: int) -> None:
        self.ranges: dict[int, tuple[list[int], list[int]]] = {}
        self.active: dict[int, tuple[int, str]] = {}
        for col in set(columns):
            ordered = sorted(
                (m.top, m.bottom)
                for m in merges
                if m.left == col + 1 and m.top > header and m.top != m.bottom
            )
            if any(
                first[1] >= second[0] for first, second in zip(ordered, ordered[1:], strict=False)
            ):
                raise SourceFormatError("Пересекающиеся объединения в колонке категорий")
            self.ranges[col] = ([start for start, _ in ordered], [end for _, end in ordered])

    def value(self, col: int, row: int, value: str | None) -> str | None:
        begins, ends = self.ranges[col]
        index = bisect_right(begins, row) - 1
        if index < 0 or ends[index] < row:
            return value
        if begins[index] == row and value is not None:
            self.active[col] = (row, value)
        saved = self.active.get(col)
        return saved[1] if saved and saved[0] == begins[index] else value
