# app/infrastructure/sources/vseinstrumenti/catalog_parser.py
"""Потоковый разбор московской YML-выгрузки ВсеИнструменты.ру."""

import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import TemporaryFile
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as ZlibError

from lxml import etree

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.application.vi_openapi import MOSCOW

VERSION = "vi-openapi-yml/1"
MAX_ZIP = 1024**3
MAX_XML = 6 * 1024**3
MEMBER = "new_msk.xml"
_PROLOG = re.compile(
    rb'^\s*(?:<\?xml\s+[^?<>]{1,200}\?>\s*)?(?:<!DOCTYPE\s+yml_catalog\s+SYSTEM\s+"shops\.dtd"\s*>\s*)?<yml_catalog[\s>]'
)
_SKU = re.compile(r"[0-9]{1,18}")


class DiskRows:
    """Повторное последовательное чтение строк без удержания исходного каталога в памяти."""

    def __init__(self, directory: Path) -> None:
        self.file = TemporaryFile(dir=directory, mode="w+b")

    def append(self, row: dict) -> None:
        self.file.write(
            json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
            + b"\n"
        )

    def __iter__(self) -> Iterator[dict]:
        self.file.seek(0)
        return (json.loads(line) for line in self.file)

    def close(self) -> None:
        self.file.close()


@contextmanager
def events(path: Path):
    try:
        with ZipFile(path) as archive:
            if path.stat().st_size > MAX_ZIP or archive.namelist() != [MEMBER]:
                raise SourceFormatError("Ожидается архив OpenAPI с одним файлом new_msk.xml", 200)
            info = archive.getinfo(MEMBER)
            if (
                info.flag_bits & 1
                or info.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                or not 0 < info.file_size <= min(MAX_XML, 150 * info.compress_size)
            ):
                raise SourceFormatError(
                    "Недопустимый размер или способ сжатия каталога OpenAPI", 200
                )
            with archive.open(info) as stream:
                header = stream.peek(1024)[:1024].removeprefix(b"\xef\xbb\xbf")
                if not _PROLOG.match(header):
                    raise SourceFormatError(
                        "Неподдерживаемая структура XML или объявление DTD", 200
                    )
                yield etree.iterparse(
                    stream,
                    events=("end",),
                    tag=("category", "offer", "yml_catalog"),
                    no_network=True,
                    resolve_entities=False,
                    load_dtd=False,
                    huge_tree=False,
                )
    except (BadZipFile, EOFError, ZlibError, etree.XMLSyntaxError, NotImplementedError) as exc:
        raise SourceFormatError("Повреждён XML или ZIP каталога OpenAPI", 200) from exc


def clear_element(node) -> None:
    parent = node.getparent()
    node.clear()
    while node.getprevious() is not None:
        del parent[0]


def generation(node) -> datetime:
    try:
        return datetime.strptime(node.get("date", ""), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise SourceFormatError("Не распознана дата формирования каталога OpenAPI", 200) from None


def validate_offer(node) -> str:
    sku = node.findtext("sku", "").strip()
    offers = node.getparent()
    shop = offers.getparent() if offers is not None else None
    root = shop.getparent() if shop is not None else None
    if (
        not _SKU.fullmatch(sku)
        or not node.findtext("name", "").strip()
        or root is None
        or root.tag != "yml_catalog"
        or root.getparent() is not None
        or offers.tag != "offers"
        or shop.tag != "shop"
    ):
        raise SourceFormatError("Не распознана товарная запись каталога OpenAPI", 200)
    return sku


def inspect_catalog(path: Path) -> date:
    """Проверяет весь XML и CRC до положительного статуса подключения."""
    seen = set()
    generated = None
    with events(path) as nodes:
        for _, node in nodes:
            if node.tag == "offer":
                sku = validate_offer(node)
                if sku in seen:
                    raise SourceFormatError(f"Повтор SKU {sku} в каталоге OpenAPI", 200)
                seen.add(sku)
            elif node.tag == "yml_catalog" and node.getparent() is None:
                generated = generation(node)
            if node.getparent() is not None:
                clear_element(node)
    if not seen or not generated:
        raise SourceFormatError("В каталоге OpenAPI нет товарных записей", 200)
    return generated.date()


def category_path(key: str, categories: dict, cache: dict) -> list[str]:
    if key not in cache:
        path, visited = [], set()
        current = key
        while current in categories:
            if current in visited or len(visited) >= 64:
                raise SourceFormatError("Некорректная иерархия рубрик OpenAPI", 200)
            visited.add(current)
            name, current = categories[current]
            path.append(name)
        cache[key] = path[::-1]
    return cache[key]


def amount(value, *, required: bool = False):
    if value is None and not required:
        return None
    try:
        number = Decimal(str(value))
        if (
            not number.is_finite()
            or number < 0
            or number >= 10**16
            or number.as_tuple().exponent < -8
        ):
            raise InvalidOperation
        return str(number)
    except (InvalidOperation, ValueError):
        raise SourceFormatError("Некорректная цена или остаток в ответе products", 200) from None


def offer_row(node, sku: str, n: int, groups: list[str], quote: dict | None, region: str) -> dict:
    raw = {
        k: node.findtext(k)
        for k in (
            "sku",
            "product_code",
            "name",
            "model",
            "vendor",
            "vendorCode",
            "currencyId",
            "price",
            "oldprice",
            "categoryId",
            "url",
            "barcode",
        )
        if node.findtext(k)
    }
    raw.update(item_code=sku, offer_id=node.get("id"), available=node.get("available"))
    values = {
        "sku": sku,
        "name": raw["name"],
        "brand": raw.get("vendor"),
        "model": raw.get("model"),
        "article": raw.get("vendorCode"),
        "info_url": raw.get("url"),
        "category_path": groups,
        "price_flags": {"listed_price": "missing"},
        "vat_mode": "unknown",
    }
    if params := [
        {"name": el.get("name"), "value": el.text, "unit": el.get("unit")}
        for el in node.iterchildren("param")
    ]:
        raw["param"] = params
    if quote is not None:
        prices = quote.get("prices")
        if not isinstance(prices, dict) or str(quote.get("sku")) != sku:
            raise SourceFormatError("Ответ products не подтверждает SKU и договорную цену", 200)
        # Рублёвая валюта подтверждена московским каталогом для того же SKU.
        currency = "RUB" if region == MOSCOW and raw.get("currencyId") in ("RUR", "RUB") else None
        stock = quote.get("stock") or {}
        crumbs = quote.get("breadcrumbs") or groups
        if (
            not isinstance(stock, dict)
            or not isinstance(crumbs, list)
            or not all(isinstance(c, str) for c in crumbs)
        ):
            raise SourceFormatError("Некорректные рубрики или остатки в ответе products", 200)
        values.update(
            name=quote.get("name") or values["name"],
            article=quote.get("productCode") or values["article"],
            brand=quote.get("brandName") or values["brand"],
            unit=quote.get("unit"),
            info_url=quote.get("siteUrl") or values["info_url"],
            category_path=crumbs,
            currency=currency,
            listed_price=amount(prices.get("price"), required=True),
            price_flags={"listed_price": "numeric"},
            available_quantity=amount(stock.get("atWarehouse")),
        )
        raw.update(products=quote, quote_region_id=region, unit=values["unit"])
    return {
        "source_key": sku,
        "primary": True,
        "sheet": MEMBER,
        "row": n,
        "raw": raw,
        "values": values,
    }


def parse_catalog(path: Path, source: dict, checkpoint: Callable) -> SourcePriceList:
    rows = DiskRows(path.parent)
    categories, paths, seen = {}, {}, set()
    quotes = source.get("vi_quotes", {})
    stamp = None
    try:
        with events(path) as nodes:
            for _, node in nodes:
                if node.tag == "category":
                    categories[node.get("id")] = (node.text or "", node.get("parentId"))
                elif node.tag == "offer":
                    sku = validate_offer(node)
                    if sku in seen:
                        raise SourceFormatError(f"Повтор SKU {sku} в каталоге OpenAPI", 200)
                    seen.add(sku)
                    group = category_path(node.findtext("categoryId", ""), categories, paths)
                    rows.append(
                        offer_row(
                            node,
                            sku,
                            len(seen),
                            group,
                            quotes.get(sku),
                            source["config"]["region_id"],
                        )
                    )
                    if len(seen) % 2000 == 0:
                        checkpoint(len(seen), None)
                elif node.getparent() is None:
                    stamp = generation(node)
                if node.getparent() is not None:
                    clear_element(node)
        if not seen or not stamp or quotes.keys() - seen:
            raise SourceFormatError("Каталог пуст, неполон или не содержит выбранный SKU", 200)
        checkpoint(len(seen), len(seen))
        counts = {
            "product_rows": len(seen),
            "unique_items": len(seen),
            "priced_rows": len(quotes),
            "categories": len(categories),
            "errors": 0,
            "file_format": "zip",
            "feed_generated_at": stamp.isoformat(),
            "feed_region": "Москва",
            "price_region": "Москва"
            if source["config"]["region_id"] == MOSCOW
            else source["config"]["region_id"],
        }
        return SourcePriceList(stamp.date(), rows, [], counts, [], VERSION)
    except BaseException:
        rows.close()
        raise
