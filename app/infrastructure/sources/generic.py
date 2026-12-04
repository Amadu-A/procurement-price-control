# app/infrastructure/sources/generic.py
"""Адаптер структурированных книг XLSX и согласованных товарных страниц."""

from collections.abc import Callable
from pathlib import Path
from zipfile import BadZipFile

from lxml import etree, html
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.domain.catalog import fingerprint, json_value, normalize_text, normalized
from app.infrastructure.sources.santech.parser import SantechParser
from app.infrastructure.sources.santech.rules import HEADERS, PRICES, dates, identifier, key, prices

_HEADERS = {**HEADERS, "цена": "listed_price", "price": "listed_price", "код товара": "item_code"}
_PRICE_NAMES = {*PRICES, "listed_price"}
_KEYS = ("item_code", "sku", "ens_number", "jde_number", "article")


def product_row(raw: dict, config: dict, sheet: str, number: int) -> dict:
    values = {field: normalize_text(value) for field, value in raw.items()}
    values.update(config.get("commercial", {}))
    flags = {}
    for field in _PRICE_NAMES:
        values[field], flags[field] = prices(raw.get(field))
    values["price_flags"] = flags
    if values.get("name") is None:
        raise SourceFormatError(f"Строка {number}: отсутствует наименование")
    code = (
        values.get(config["key_field"])
        if config.get("key_field")
        else next(
            (values[k] for k in _KEYS if values.get(k)),
            None,
        )
    )
    source_key = code or fingerprint(
        [
            normalized(values.get(k))
            for k in ("name", "manufacturer", "mpn", "model", "technical_characteristics", "unit")
        ]
    )
    if "invalid" in flags.values():
        raise SourceFormatError(f"Строка {number}: некорректная цена")
    return {
        "sheet": sheet,
        "row": number,
        "raw": json_value(raw),
        "values": values,
        "source_key": source_key,
        "primary": True,
    }


class GenericParser(SantechParser):
    def parse_configured(
        self,
        path: Path,
        config: dict,
        checkpoint: Callable[[int, int | None], None],
    ) -> SourcePriceList:
        try:
            self.validate_zip(path)
            book = load_workbook(path, read_only=True, keep_links=False)
            try:
                return self.read_book(book, config, checkpoint)
            finally:
                book.close()
        except (BadZipFile, InvalidFileException, etree.LxmlError, KeyError, OSError) as error:
            raise SourceFormatError("Не удалось прочитать Excel-прайс") from error

    def read_book(
        self, book, config: dict, checkpoint: Callable[[int, int | None], None]
    ) -> SourcePriceList:
        if len(book.worksheets) > self.settings.upload_max_sheets:
            raise SourceFormatError("Превышен лимит листов")
        sheets = [book[config["sheet"]]] if config.get("sheet") else book.worksheets
        selected = []
        aliases = {
            **_HEADERS,
            **{key(label): field for field, label in config.get("columns", {}).items()},
        }
        for sheet in sheets:
            found_dates = set()
            for n, row in enumerate(sheet.iter_rows(max_row=128, max_col=256, values_only=True), 1):
                columns = [
                    (aliases.get(key(value)), i) for i, value in enumerate(row) if value is not None
                ]
                recognized = [(f, i) for f, i in columns if f]
                fields = dict(recognized)
                if (
                    config.get("header_row") not in {None, n}
                    or "name" not in fields
                    or not fields.keys() & _PRICE_NAMES
                ):
                    for value in row:
                        if value is not None:
                            found_dates.update(dates(value))
                    continue
                if len(fields) != len(recognized):
                    raise SourceFormatError("В прайсе есть неоднозначные заголовки")
                if config.get("key_field") and config["key_field"] not in fields:
                    raise SourceFormatError("Столбец ключа отсутствует в прайсе")
                selected.append((sheet, n, fields, found_dates))
                break
        if len(selected) != 1:
            raise SourceFormatError(
                "Не удалось определить единственный лист с колонками названия и цены"
            )
        sheet, header, fields, found_dates = selected[0]
        width = max(fields.values()) + 1
        rows = []
        signatures = {}
        for n, cells in enumerate(sheet.iter_rows(min_row=header + 1, max_col=width), header + 1):
            if n % 512 == 0:
                checkpoint(n - header, sheet.max_row - header if sheet.max_row else None)
            if (
                n - header > self.settings.upload_max_rows
                or n * width > self.settings.upload_max_cells
            ):
                raise SourceFormatError("Превышен лимит строк или ячеек Excel")
            if not any(cell.value is not None for cell in cells):
                continue
            if any(cells[i].data_type in {"f", "e"} for i in fields.values()):
                raise SourceFormatError(f"Строка {n}: формула или ошибка в товарной колонке")
            raw = {f: identifier(cells[i]) for f, i in fields.items()}
            if aliases.get(key(raw.get("name"))) == "name":
                continue
            row = product_row(raw, config, sheet.title, n)
            item_key = row["source_key"]
            signature = fingerprint(row["values"])
            if item_key in signatures and signatures[item_key] != signature:
                raise SourceFormatError(f"Строка {n}: конфликт ключа товарной позиции")
            row["primary"] = item_key not in signatures
            signatures[item_key] = signature
            rows.append(row)
        if not rows:
            raise SourceFormatError("В прайсе нет товарных строк")
        return SourcePriceList(
            next(iter(found_dates)) if len(found_dates) == 1 else None,
            rows,
            [],
            {
                "product_rows": len(rows),
                "unique_items": len(signatures),
                "errors": 0,
                "priced_rows": sum("numeric" in r["values"]["price_flags"].values() for r in rows),
            },
            [],
            "generic-xlsx-v1",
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
    row = product_row(raw, config, "HTML", 1)
    return SourcePriceList(None, [row], [], {"product_rows": 1, "errors": 0}, [], "generic-web-v1")
