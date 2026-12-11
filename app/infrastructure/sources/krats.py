# app/infrastructure/sources/krats.py
"""Профиль мембранных баков KRATS для общего загрузчика структурированных XLSX."""

import re
from collections import Counter
from collections.abc import Callable, Iterator
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from zipfile import ZipFile

from lxml import etree
from openpyxl import Workbook
from openpyxl.cell.read_only import EmptyCell, ReadOnlyCell
from openpyxl.worksheet._read_only import ReadOnlyWorksheet

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.domain.xlsx_profile import header_key
from app.infrastructure.sources.generic import GenericParser, product_row
from app.infrastructure.sources.santech.rules import dates, identifier
from app.infrastructure.sources.xlsx_structure import structure

VERSION = "krats-tanks-v1"
DEFAULT_SHEET = "Мембранные баки"
HEADERS = {
    "article": "Артикул",
    "name": "Номенклатура",
    "pressure": "Макс. рабочее давление, бар",
    "gauge": "Манометр",
    "thread": "Сист. соед.",
    "purchase_price": "Дилер",
    "extra_price": "МОЦ",
    "retail_price": "РРЦ",
}
TARIFFS = ("purchase_price", "extra_price", "retail_price")
SECTION = re.compile(
    r"(?:расширительные баки|гидроаккумуляторы)\s+для\s+(отопления|водоснабжения)", re.I
)
THREAD = re.compile(r'G\s*(\d+(?:-\d+)?(?:/\d+)?)\s*["″]\s*([MF])', re.I)
SCALE = Decimal("0.00000001")


def numeric_rows(
    archive: ZipFile, sheet: ReadOnlyWorksheet
) -> Iterator[tuple[int, dict[str, str]]]:
    """Читает денежные литералы OOXML до преобразования Excel-чисел в float."""
    with archive.open(sheet._worksheet_path) as stream:
        for _, row in etree.iterparse(
            stream,
            events=("end",),
            tag="{*}row",
            load_dtd=False,
            no_network=True,
            resolve_entities=False,
        ):
            values = {
                cell.get("r"): cell.findtext("{*}v")
                for cell in row.iterfind("{*}c")
                if cell.get("t", "n") == "n" and cell.find("{*}v") is not None
            }
            yield int(row.get("r")), values
            row.clear()
            while row.getprevious() is not None:
                del row.getparent()[0]


def tariff(cell: ReadOnlyCell | EmptyCell, exact: dict[str, str]) -> tuple[str, str]:
    if cell.data_type in {"f", "e"}:
        raise SourceFormatError("В исходной цене обнаружена формула или ошибка Excel")
    text = exact.get(getattr(cell, "coordinate", None)) if cell.data_type == "n" else cell.value
    if isinstance(text, str) and header_key(text) in {"под заказ", "по запросу"}:
        return text, "по запросу"
    try:
        original = str(text)
        value = Decimal(original.replace("\xa0", "").replace(" ", "").replace(",", "."))
        if not value.is_finite() or not 0 < value < 10**12:
            raise ValueError
        return original, format(value.quantize(SCALE, rounding=ROUND_HALF_UP), "f")
    except (ValueError, InvalidOperation) as exc:
        raise SourceFormatError(
            "Отсутствует положительная цена или обозначение «под заказ»"
        ) from exc


def tank_facts(
    article: str,
    name: str,
    group: re.Match[str],
    pressure: str | None,
    gauge: str | None,
    thread: str | None,
) -> tuple[str | None, list[dict]]:
    kind = "Гидроаккумулятор" if "гидроаккумулятор" in name.lower() else "Расширительный бак"
    if kind == "Расширительный бак" and not re.search(r"расширительн\w*\s+бак", name, re.I):
        raise SourceFormatError("Неизвестный тип изделия в группе мембранных баков")
    service = "отопление" if group[1].lower() == "отопления" else "водоснабжение"
    params = []

    def add(label: str, value: str, unit: str | None = None) -> None:
        params.append(dict(name=label, value=value, unit=unit))

    add("Бренд", "KRATS")
    add("Тип изделия", kind)
    add("Назначение", service)
    add("Техническое обозначение", article)
    match = re.match(r"^([A-Z]+(?:-[A-Z]+)*)-(?=\d)", article)
    series = match[1] if match else None
    if series:
        add("Серия", series)
    if vol := re.search(r"(?<![\d.,])(\d+(?:[.,]\d+)?)\s*л\b", name, re.I):
        add("Объем", vol[1], "л")
    if pressure:
        if not re.fullmatch(r"\d+(?:[.,]\d+)?", pressure):
            raise SourceFormatError("Некорректное максимальное рабочее давление")
        add("Максимальное рабочее давление", pressure, "бар")
    if gauge:
        indicator = {"да": "да", "-": "нет", "нет": "нет"}.get(gauge.strip().lower())
        if indicator is None:
            raise SourceFormatError("Неизвестное обозначение манометра")
        add("Наличие манометра", indicator)
    if thread:
        size = THREAD.fullmatch(thread.strip())
        if not size:
            raise SourceFormatError("Не распознано обозначение присоединительной резьбы")
        add("Присоединительная резьба", f"G {size[1]}″ {size[2].upper()}")
        add(
            "Тип присоединения",
            "наружная резьба" if size[2].upper() == "M" else "внутренняя резьба",
        )
    if re.search(r"вертикальн", name, re.I):
        add("Исполнение", "вертикальное")
    elif re.search(r"горизонт", name, re.I):
        add("Исполнение", "горизонтальное")
    if re.search(r"без ножек", name, re.I):
        add("Наличие ножек", "нет")
    elif feet := re.search(r"ножки(?:\s+([LS])\b)?", name, re.I):
        add("Наличие ножек", "да")
        if feet[1]:
            add("Тип опоры", feet[1].upper())
    if "площадк" in name.casefold():
        add("Монтажная площадка", "нет" if re.search(r"без площадки", name, re.I) else "есть")
    return series, params


def tank_row(
    cells: tuple,
    columns: dict[str, int],
    numbers: dict[str, str],
    section: re.Match[str],
    config: dict,
    sheet: str,
    n: int,
) -> dict:
    selected = {k: cells[index] for k, index in columns.items()}
    if any(c.data_type in {"f", "e"} for c in selected.values()):
        raise SourceFormatError("Формула или ошибка в исходной товарной ячейке")
    item = {k: identifier(c) for k, c in selected.items()}
    article, name = item["article"], item["name"]
    if not article or not name:
        raise SourceFormatError("Для товарной строки обязательны артикул и наименование")
    prices = {k: tariff(selected[k], numbers) for k in TARIFFS}
    series, params = tank_facts(
        article, name, section, item["pressure"], item["gauge"], item["thread"]
    )
    raw = dict(
        article=article,
        mpn=article,
        brand="KRATS",
        name=name,
        series=series,
        unit="шт",
        purchase_price=prices["purchase_price"][1],
        retail_price=prices["retail_price"][1],
    )
    row = product_row(raw, config, sheet, n, "purchase_price")
    row["source_key"] = article
    row["values"]["category_path"] = [section[0]]
    terms = {
        "original_prices": {HEADERS[k]: v[0] for k, v in prices.items()},
        "price_labels": {"listed_price": "Дилерская цена", "retail_price": "РРЦ"},
        "additional_prices": {"МОЦ": prices["extra_price"][1]}
        if prices["extra_price"][1] != "по запросу"
        else {},
    }
    if all(v[1] == "по запросу" for v in prices.values()):
        terms["price_status_label"] = "Под заказ"
    row["raw"].update(
        param=params,
        source_terms=terms,
        source_group=section[0],
        source_cells={
            c.column_letter: (prices[k][0] if k in prices else c.value)
            for k, c in selected.items()
            if hasattr(c, "column_letter")
        },
    )
    return row


class KratsParser(GenericParser):
    def read_book(
        self,
        book: Workbook,
        archive: ZipFile,
        config: dict,
        checkpoint: Callable[[int, int | None], None],
    ) -> SourcePriceList:
        sheet_name = config.get("sheet") or DEFAULT_SHEET
        if (
            sheet_name not in book.sheetnames
            or len(book.worksheets) > self.settings.upload_max_sheets
        ):
            raise SourceFormatError("Не найден товарный лист профиля KRATS")
        sheet = book[sheet_name]
        shape = structure(archive, sheet, self.settings, checkpoint)
        if (
            shape.rows > self.settings.upload_max_rows
            or shape.rows * shape.width > self.settings.upload_max_cells
        ):
            raise SourceFormatError("Превышен допустимый размер прайса KRATS")
        rows, groups = [], []
        seen = set()
        found_dates = set()
        columns = {}
        section = None
        header_labels = {header_key(v): k for k, v in HEADERS.items()}
        with_numbers = numeric_rows(archive, sheet)
        marker = next(with_numbers, None)
        try:
            for n, cells in enumerate(sheet.iter_rows(max_row=shape.rows, max_col=shape.width), 1):
                numbers = {}
                if marker is not None and marker[0] == n:
                    numbers = marker[1]
                    marker = next(with_numbers, None)
                if n % 128 == 0:
                    checkpoint(n, shape.rows)
                labels = [header_key(c.value) if c.value is not None else "" for c in cells]
                if "артикул" in labels or "номенклатура" in labels:
                    if any(labels.count(label) != 1 for label in header_labels):
                        raise SourceFormatError(
                            f"{sheet_name}:{n}: неполная или неоднозначная шапка KRATS"
                        )
                    columns = {field: labels.index(label) for label, field in header_labels.items()}
                    continue
                group = next(
                    (
                        m
                        for c in cells
                        if isinstance(c.value, str)
                        and (m := SECTION.fullmatch(" ".join(c.value.split())))
                    ),
                    None,
                )
                if group:
                    section = group
                    columns = {}
                    groups.append(
                        dict(
                            kind="category",
                            sheet=sheet_name,
                            row=n,
                            level=1,
                            path=[section[0]],
                            codes=[None],
                        )
                    )
                    continue
                if not columns:
                    if section and any(c.value is not None for c in cells):
                        raise SourceFormatError(
                            f"{sheet_name}:{n}: товарная строка до шапки таблицы"
                        )
                    for c in cells:
                        if c.value is not None:
                            found_dates.update(dates(c.value))
                    continue
                if not any(cells[i].value is not None for i in columns.values()):
                    continue
                keys = [cells[columns[k]].value for k in ("article", "name")]
                if not any(keys):
                    continue
                if any(k is None for k in keys) and any(
                    re.fullmatch(r"(?:итого|всего)(?: по заказу)?[:.]?", str(k).strip(), re.I)
                    for k in keys
                    if k
                ):
                    continue
                if not section:
                    raise SourceFormatError(f"{sheet_name}:{n}: не задана товарная группа")
                try:
                    row = tank_row(cells, columns, numbers, section, config, sheet_name, n)
                except SourceFormatError as exc:
                    raise SourceFormatError(f"{sheet_name}:{n}: {exc}") from exc
                if row["source_key"] in seen:
                    raise SourceFormatError(
                        f"{sheet_name}:{n}: повтор артикула {row['source_key']}"
                    )
                seen.add(row["source_key"])
                rows.append(row)
        finally:
            with_numbers.close()
        if not rows or len(found_dates) > 1:
            raise SourceFormatError("Не определена товарная область или дата прайса KRATS")
        count = len(rows)
        statuses = Counter(r["values"]["price_flags"]["listed_price"] for r in rows)
        counts = dict(
            product_rows=count,
            unique_items=count,
            repeat_rows=0,
            priced_rows=statuses["numeric"],
            purchase_prices=statuses["numeric"],
            on_request=statuses["on_request"],
            retail_prices=sum(r["observed_prices"]["retail_price"] == "numeric" for r in rows),
            categorized_rows=count,
            categories=len(groups),
            category_levels={"1": len(groups)},
            max_category_depth=1,
            warnings=0,
            errors=0,
        )
        checkpoint(shape.rows, shape.rows)
        return SourcePriceList(next(iter(found_dates), None), rows, groups, counts, [], VERSION)
