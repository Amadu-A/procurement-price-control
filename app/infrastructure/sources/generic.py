# app/infrastructure/sources/generic.py
"""Потоковая обработка структурированных XLSX и согласованных карточек товаров."""

import re
from collections import Counter
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from lxml import etree, html
from openpyxl import load_workbook
from openpyxl.utils.cell import column_index_from_string, coordinate_to_tuple, get_column_letter
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet._read_only import ReadOnlyWorksheet

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.application.supplier_enrichment import product_url
from app.domain import valtec
from app.domain.catalog import fingerprint, json_value, normalize_text, normalized
from app.domain.xlsx_profile import (
    KEY_FIELDS,
    PRICE_FIELDS,
    TARIFF_FIELDS,
    TAX_FIELDS,
    header_key,
    normalize_unit,
)
from app.infrastructure.sources.santech.parser import SantechParser
from app.infrastructure.sources.santech.rules import SERVICE, dates, identifier, prices
from app.infrastructure.sources.xlsx_categories import Categories
from app.infrastructure.sources.xlsx_structure import (
    HEADER_ROWS,
    ColumnMerges,
    Header,
    SheetStructure,
    find_header,
    structure,
)

XLSX_VERSION = "generic-xlsx-v7"
WEB_VERSION = "generic-web-v1"
_QUANTITIES = {
    "pack_quantity",
    "minimum_order_quantity",
    "order_increment",
    "available_quantity",
    "price_quantity",
    "vat_rate",
}
_ZERO_ALLOWED = {"available_quantity", "vat_rate"}
_ID_FIELDS = {*KEY_FIELDS, "mpn"}


def primary_price(fields: set[str], config: dict) -> str | None:
    chosen = (config.get("pricing") or {}).get("purchase_price_field")
    if chosen:
        if chosen not in fields:
            raise SourceFormatError(f"Настроенная основная цена {chosen} не найдена")
        return chosen
    if "purchase_price" in fields and not fields & (TAX_FIELDS | {"listed_price"}):
        return "purchase_price"
    if fields & TARIFF_FIELDS:
        raise SourceFormatError("Укажите основную закупочную цену в профиле источника")
    if "listed_price" in fields and not fields & TAX_FIELDS:
        return "listed_price"
    # Традиционный прайс может содержать обе налоговые формы одной цены.
    return None


def product_row(
    raw: dict,
    config: dict,
    sheet: str,
    number: int,
    chosen: str | None = None,
) -> dict:
    values = {field: normalize_text(value) for field, value in raw.items()}
    values.update(
        {
            key: value
            for key, value in config.get("commercial", {}).items()
            if values.get(key) is None and value is not None
        }
    )
    if values.get("name") is None:
        raise SourceFormatError(f"{sheet}:{number}: отсутствует наименование")
    for field in _ID_FIELDS:
        values[field] = raw.get(field)
    # Исходное написание, включая ² и ½, требуется в предложении. Ключи нормализуются отдельно.
    for field in ("name", "brand"):
        if raw.get(field) is not None:
            values[field] = raw[field]
    identity_unit = values.get("unit")
    for field in ("unit", "price_unit"):
        if values.get(field):
            values[field] = normalize_unit(values[field])
    if values.get("vat_mode") and values["vat_mode"] not in {
        "included",
        "excluded",
        "no_vat",
        "unknown",
    }:
        raise SourceFormatError(f"{sheet}:{number}: некорректный режим НДС")
    if values.get("currency"):
        currency = str(values["currency"]).upper()
        if len(currency) != 3 or not currency.isascii() or not currency.isalpha():
            raise SourceFormatError(f"{sheet}:{number}: некорректная валюта")
        values["currency"] = currency
    for field in _QUANTITIES:
        if values.get(field) is None:
            continue
        value, status = prices(values[field])
        if (
            value is None
            or status != "numeric"
            or (Decimal(value).is_zero() and field not in _ZERO_ALLOWED)
        ):
            if field == "available_quantity" and (
                not config.get("columns", {}).get(field)
                or normalized(values[field]) == "под заказ"
                or re.fullmatch(r">\s*\d+(?:[.,]\d+)?", str(values[field]))
            ):
                # Неоднозначное «Наличие» может быть текстовым статусом.
                values[field] = None
                continue
            raise SourceFormatError(f"{sheet}:{number}: некорректное поле {field}")
        values[field] = value
    if raw.get("lead_time_days") is not None:
        duration, status = prices(raw["lead_time_days"])
        if (
            status == "numeric"
            and Decimal(duration) == int(Decimal(duration))
            and 0 <= Decimal(duration) <= 2147483647
        ):
            values["lead_time_days"] = int(Decimal(duration))
        elif not any(c.isalpha() for c in str(raw["lead_time_days"])):
            raise SourceFormatError(f"{sheet}:{number}: некорректный срок поставки")
        else:
            values["lead_time_days"] = None
    if raw.get("info_url"):
        values["info_url"] = product_url(raw["info_url"])
    normalized_prices = {field: prices(raw[field]) for field in sorted(PRICE_FIELDS & raw.keys())}
    if any(status == "invalid" for _, status in normalized_prices.values()):
        raise SourceFormatError(f"{sheet}:{number}: некорректная цена")
    values.update(
        {
            field: amount
            for field, (amount, _) in normalized_prices.items()
            if field in TARIFF_FIELDS
        }
    )
    selected = (
        {f: normalized_prices[f] for f in sorted(TAX_FIELDS & normalized_prices.keys())}
        if chosen in TAX_FIELDS or chosen is None
        else {"listed_price": normalized_prices.get(chosen, (None, "missing"))}
    )
    if chosen is None and "listed_price" in normalized_prices:
        selected["listed_price"] = normalized_prices["listed_price"]
    if not selected:
        # Сохраняется прежний контракт плоских XLSX и HTML, включая пустую цену.
        selected = {"listed_price": normalized_prices.get("listed_price", (None, "missing"))}
    if selected.keys() & TAX_FIELDS and not values.get("vat_mode"):
        if chosen in TAX_FIELDS or selected.get("price_with_vat", (None,))[0] is not None:
            values["vat_mode"] = "excluded" if chosen == "price_without_vat" else "included"
        elif selected.get("price_without_vat", (None,))[0] is not None:
            values["vat_mode"] = "excluded"
    if chosen in TARIFF_FIELDS:
        dest = {"included": "price_with_vat", "excluded": "price_without_vat"}.get(
            values.get("vat_mode")
        )
        if dest:
            selected[dest] = selected.pop("listed_price")
    for field in ("listed_price", *TAX_FIELDS):
        values[field] = selected.get(field, (None, "missing"))[0]
    values["price_flags"] = {field: status for field, (_, status) in selected.items()}
    pricing = {
        "purchase_price_field": chosen,
        **(
            {"vat_by_field": tax_fields}
            if (tax_fields := (config.get("pricing") or {}).get("vat_by_field"))
            else {}
        ),
        "vat_mode": values.get("vat_mode"),
        "currency": values.get("currency"),
    }
    source_key = (
        values.get(config["key_field"])
        if config.get("key_field")
        else next(
            (values[k] for k in KEY_FIELDS if values.get(k)),
            None,
        )
    )
    if config.get("key_field") and not source_key:
        raise SourceFormatError(f"{sheet}:{number}: отсутствует настроенный ключ товара")
    source_key = source_key or fingerprint(
        [
            normalized(identity_unit if k == "unit" else values.get(k))
            for k in ("name", "manufacturer", "mpn", "model", "technical_characteristics", "unit")
        ]
    )
    return {
        "sheet": sheet,
        "row": number,
        "raw": json_value(raw),
        "values": values,
        "source_key": source_key,
        "primary": True,
        "pricing": pricing,
        "observed_prices": {field: status for field, (_, status) in normalized_prices.items()},
    }


def mark_duplicate(item: dict, signatures: dict[str, str]) -> None:
    """Разделы не меняют коммерческое предложение. Расхождения разбирает общий импорт."""
    key = item["source_key"]
    values = item["values"]
    signature = fingerprint(
        {
            k: (normalize_text(v) if k in {"name", "brand"} else v)
            for k, v in values.items()
            if k != "category_path"
        }
    )
    if key in signatures and signatures[key] != signature:
        item["duplicate_conflict"] = True
    item["primary"] = key not in signatures
    signatures[key] = signature


class GenericParser(SantechParser):
    def parse_configured(
        self,
        path: Path,
        config: dict,
        checkpoint: Callable[[int, int | None], None],
    ) -> SourcePriceList:
        try:
            self.validate_zip(path)
            with ZipFile(path) as archive:
                book = load_workbook(path, read_only=True, keep_links=False)
                try:
                    return self.read_book(book, archive, config, checkpoint)
                finally:
                    book.close()
        except SourceFormatError:
            raise
        except (
            BadZipFile,
            InvalidFileException,
            etree.LxmlError,
            KeyError,
            OSError,
            ValueError,
        ) as error:
            raise SourceFormatError("Не удалось прочитать Excel-прайс") from error

    def read_book(
        self,
        book,
        archive: ZipFile,
        config: dict,
        checkpoint: Callable[[int, int | None], None],
    ) -> SourcePriceList:
        if len(book.worksheets) > self.settings.upload_max_sheets:
            raise SourceFormatError("Превышен лимит листов")
        names = config.get("sheets") or ([config["sheet"]] if config.get("sheet") else [])
        if names and set(names) - set(book.sheetnames):
            raise SourceFormatError("Настроенный товарный лист Excel не найден")
        sheets = (
            [book[name] for name in names]
            if names
            else [s for s in book.worksheets if s.title != config.get("notes_sheet")]
        )
        selected = []
        used_cells = 0
        for sheet in sheets:
            shape = structure(
                archive,
                sheet,
                self.settings,
                checkpoint,
                outlines=(config.get("categories") or {}).get("level_method") == "outline",
            )
            used_cells += shape.rows * shape.width
            if used_cells > self.settings.upload_max_cells:
                raise SourceFormatError("Превышен общий лимит ячеек Excel")
            if not shape.width or not shape.rows:
                if names:
                    raise SourceFormatError(f"Лист {sheet.title}: пустой лист")
                continue
            raw_header = list(
                sheet.iter_rows(
                    max_row=min(shape.rows, HEADER_ROWS),
                    max_col=shape.width,
                    values_only=True,
                )
            )
            normalized_header = [
                [header_key(value) if value is not None else "" for value in row]
                for row in raw_header
            ]
            header = find_header(normalized_header, shape.merges, config)
            if header is None:
                if names:
                    raise SourceFormatError(f"Лист {sheet.title}: не найдена настроенная шапка")
                continue
            if config.get("key_field") and config["key_field"] not in header.fields:
                raise SourceFormatError(f"Лист {sheet.title}: столбец ключа не найден")
            if shape.rows - header.last > self.settings.upload_max_rows:
                raise SourceFormatError(f"Лист {sheet.title}: превышен лимит товарной области")
            selected.append((sheet, shape, header, raw_header))
        if not selected:
            raise SourceFormatError("Не найдены колонки названия товара и цены")
        if not names and len({frozenset(header.fields) for _, _, header, _ in selected}) != 1:
            raise SourceFormatError(
                "Товарные листы имеют разный формат. Укажите список листов в профиле"
            )
        result = self.read_selected(selected, config, checkpoint)
        if notes := config.get("notes_sheet"):
            if notes not in book.sheetnames:
                raise SourceFormatError("Настроенный лист пояснений не найден")
            lines = [
                str(cell.value).strip()
                for row in book[notes].iter_rows(max_row=128, max_col=16)
                for cell in row
                if cell.value is not None and cell.data_type == "s"
            ]
            if sum(map(len, lines)) > 32000:
                raise SourceFormatError("Превышен лимит пояснений прайса")
            result.counts["commercial_notes"] = lines
        if region := config.get("price_region"):
            result.counts["price_region"] = region
        return result

    def read_selected(self, selected: list, config: dict, checkpoint: Callable) -> SourcePriceList:
        rows, groups = [], []
        signatures: dict[str, str] = {}
        found_dates: set[date] = set()
        counts: Counter = Counter()
        completed = 0
        row_total = sum(shape.rows - head.last for _, shape, head, _ in selected)
        for sheet, shape, head, initial in selected:
            if date_cell := config.get("date_cell"):
                day_row, day_col = coordinate_to_tuple(date_cell.upper())
                if day_row > head.last:
                    raise SourceFormatError("Ячейка даты входит в товарную область")
                if day_col <= shape.width:
                    found_dates.update(dates(initial[day_row - 1][day_col - 1]))
            else:
                for raw_row in initial[: head.first - 1]:
                    for value in raw_row:
                        if value is not None:
                            found_dates.update(dates(value))
            cats = Categories(config, head, shape)
            variant_grid = {
                "article",
                "technical_characteristics",
                "listed_price",
            } <= head.fields.keys() and any(
                "размер количество" in line for line in head.original_rows
            )
            sections = (
                {
                    m.top
                    for m in shape.merges
                    if m.left == 1 and m.right == shape.width and m.top == m.bottom
                }
                if variant_grid
                else set()
            )
            if sections and not config.get("categories"):
                for idx, line in enumerate(initial[: head.first - 1], 1):
                    if idx in sections and line[0]:
                        cats.section(str(line[0]), sheet.title, idx)
            chosen = primary_price(set(head.fields), config)

            def row_checkpoint(number: int, offset: int = completed - head.last) -> None:
                checkpoint(offset + number, row_total)

            for item in self.read_rows_for_sheet(
                sheet,
                shape,
                head,
                cats,
                chosen,
                config,
                counts,
                row_checkpoint,
                variant_grid,
                sections,
            ):
                mark_duplicate(item, signatures)
                if config.get("_valtec_public"):
                    if not variant_grid or [
                        head.fields[k]
                        for k in ("article", "name", "technical_characteristics", "listed_price")
                    ] != [1, 2, 3, 4]:
                        raise SourceFormatError(
                            f"{sheet.title} — изменилась структура публичного прайса VALTEC"
                        )
                    n = item["row"]
                    start = next(
                        (
                            m.top
                            for m in shape.merges
                            if m.left == m.right == 3 and m.top <= n <= m.bottom
                        ),
                        n,
                    )
                    valtec.describe(item, f"C{start}")
                rows.append(item)
            completed += shape.rows - head.last
            checkpoint(completed, row_total)
            groups.extend(cats.groups)
        if not rows:
            raise SourceFormatError("В прайсе нет товарных строк")
        result = {
            **dict.fromkeys(
                (
                    "priced_rows",
                    "retail_prices",
                    "wholesale_prices",
                    "purchase_prices",
                    "categorized_rows",
                    "service_rows",
                    "repeated_header_rows",
                ),
                0,
            ),
            **counts,
            "product_rows": len(rows),
            "unique_items": len(signatures),
            "repeat_rows": len(rows) - len(signatures),
            "categories": len(groups),
            "category_levels": dict(Counter(str(group["level"]) for group in groups)),
            "max_category_depth": max((group["level"] for group in groups), default=0),
            "errors": 0,
        }
        return SourcePriceList(
            next(iter(found_dates)) if len(found_dates) == 1 else None,
            rows,
            groups,
            result,
            [],
            valtec.VERSION if config.get("_valtec_public") else XLSX_VERSION,
        )

    def read_rows_for_sheet(
        self,
        sheet: ReadOnlyWorksheet,
        shape: SheetStructure,
        head: Header,
        categories: Categories,
        chosen: str | None,
        config: dict,
        counts: Counter,
        checkpoint: Callable[[int], None],
        variant_grid: bool,
        sections: set[int],
    ):
        ignored = {column_index_from_string(c) - 1 for c in config.get("ignored_columns", [])}
        if ignored.intersection(head.fields.values()):
            raise SourceFormatError("Служебная колонка содержит извлекаемое поле")
        if config.get("column_positions") and config.get("columns", {}).keys() - head.fields.keys():
            raise SourceFormatError("В шапке отсутствует обязательный настроенный столбец")
        link_col = (
            get_column_letter(head.fields["info_url"] + 1) if "info_url" in head.fields else None
        )
        repeated_index = 0
        name_column = head.fields["name"]
        names = ColumnMerges(
            [m for m in shape.merges if m.left == m.right], [name_column], head.last
        )
        for n, cells in enumerate(
            sheet.iter_rows(
                min_row=head.last + 1,
                max_row=shape.rows,
                max_col=shape.width,
            ),
            head.last + 1,
        ):
            if n % 256 == 0:
                checkpoint(n)
            present = [cell for cell in cells if cell.value is not None and str(cell.value).strip()]
            if not present:
                continue
            if any(
                cell.data_type in {"f", "e"} for i, cell in enumerate(cells) if i not in ignored
            ):
                raise SourceFormatError(f"{sheet.title}:{n}: формула или ошибка в товарной области")
            row_labels = tuple(
                header_key(cell.value) if cell.value is not None else "" for cell in cells
            )
            if row_labels == head.original_rows[repeated_index]:
                counts["repeated_header_rows"] += 1
                repeated_index = (repeated_index + 1) % len(head.original_rows)
                continue
            repeated_index = 0
            if n in sections and len(present) == 1:
                if not config.get("categories"):
                    categories.section(str(present[0].value), sheet.title, n)
                continue
            raw = {
                field: identifier(cells[i], literal_format=field in _ID_FIELDS)
                for field, i in head.fields.items()
            }
            if link_col and (target := shape.hyperlinks.get(f"{link_col}{n}")):
                raw["info_url"] = target
            if (
                categories.mode == "columns"
                and categories.config.get("skip_category_only")
                and any(raw.get(k) for k in categories.levels)
                and not any(v for k, v in raw.items() if k not in categories.levels)
            ):
                counts["category_header_rows"] += 1
                continue
            raw["name"] = names.value(name_column, n, raw.get("name"))
            if categories.is_group(raw):
                categories.push(raw, cells, sheet.title, n)
                continue
            if self.service_row(raw, present[0].value):
                counts["service_rows"] += 1
                continue
            if not raw.get("name"):
                raise SourceFormatError(f"{sheet.title}:{n}: не удалось распознать строку")
            row = product_row(raw, config, sheet.title, n, chosen)
            for field in _ID_FIELDS & head.fields.keys():
                cell = cells[head.fields[field]]
                if (
                    cell.data_type == "n"
                    and cell.value is not None
                    and raw[field] != str(cell.value)
                ):
                    row["raw"].setdefault("excel_identifiers", {})[field] = {
                        "value": str(cell.value),
                        "number_format": cell.number_format,
                        "display": raw[field],
                    }
            if variant_grid and not config.get("key_field") and raw.get("article"):
                row["source_key"] = fingerprint(
                    [
                        "article_variant",
                        normalized(raw["article"]),
                        normalized(raw.get("technical_characteristics")),
                    ]
                )
            groups = categories.for_product(raw, sheet.title, n)
            row["values"]["category_path"] = [group.name for group in groups]
            if groups:
                row["group_codes"] = [group.code for group in groups]
                counts["categorized_rows"] += 1
            counts["priced_rows"] += "numeric" in row["values"]["price_flags"].values()
            for field, target in (
                ("retail_price", "retail_prices"),
                ("wholesale_price", "wholesale_prices"),
                ("purchase_price", "purchase_prices"),
            ):
                counts[target] += row["observed_prices"].get(field) == "numeric"
            yield row

    @staticmethod
    def service_row(raw: dict, leading: object) -> bool:
        if any(raw.get(field) for field in _ID_FIELDS):
            return False
        marker = header_key(raw.get("name") or leading)
        if marker in {"итого", "всего", "итог", "subtotal", "total"}:
            return True
        return bool(SERVICE.match(str(leading).strip())) and not any(
            raw.get(field) for field in PRICE_FIELDS | {"unit", "brand", "manufacturer"}
        )


def parse_web(path: Path, config: dict) -> SourcePriceList:
    try:
        document = html.fromstring(path.read_bytes(), parser=html.HTMLParser(no_network=True))
        raw = {
            name: " ".join(str(value) for value in document.xpath(selector))
            for name, selector in config["page_fields"].items()
        }
    except (KeyError, etree.LxmlError, TypeError) as error:
        raise SourceFormatError("Не удалось разобрать настроенные поля карточки товара") from error
    if not raw.get("name") or not raw.get("listed_price"):
        raise SourceFormatError("В карточке товара отсутствует настроенное имя или цена")
    row = product_row(raw, config, "HTML", 1, "listed_price")
    return SourcePriceList(None, [row], [], {"product_rows": 1, "errors": 0}, [], WEB_VERSION)
