# app/infrastructure/sources/ldrf.py
"""Строгий потоковый разбор полного ответа ЛД. Исходный файл хранится без преобразования."""

import json
import re
from collections import Counter
from collections.abc import Iterator
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from typing import TextIO

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.domain.ldrf import FIELDS
from app.domain.ldrf_identity import technical_parameters
from app.domain.ldrf_pricing import tariffs
from app.infrastructure.sources.disk_rows import DiskRows

VERSION = "ldrf/1"
_CHUNK = 256 * 1024
_MAX_ITEM = 2 * 1024 * 1024
# Сверены с явным «за 1 шт» на лд.рф. Остаток и кратность сами по себе не задают базу.
_PIECES = {
    "Кран латунный",
    "Кран шаровой",
    "Кран регулирующий",
    "Затвор трехэксцентриковый",
    "Муфта",
    "Угольник",
    "Ниппель",
    "Тройник",
    "Заглушка",
    "Контргайка",
}


def _require(ok: object, message: str) -> None:
    if not ok:
        raise SourceFormatError(f"ЛД · {message}", 200)


def _unique(items: list) -> dict:
    obj = dict(items)
    _require(len(obj) == len(items), "повтор поля в JSON")
    return obj


def _invalid(_: str) -> None:
    raise SourceFormatError("ЛД · недопустимое число JSON", 200)


def _products(stream: TextIO) -> Iterator[dict]:
    decoder = json.JSONDecoder(
        object_pairs_hook=_unique, parse_float=Decimal, parse_constant=_invalid
    )
    buf, pos = "", 0

    def take(token: str) -> bool:
        nonlocal buf, pos
        while True:
            while pos < len(buf) and buf[pos] in " \t\r\n":
                pos += 1
            if len(buf) - pos >= len(token) and pos < len(buf):
                if token and buf.startswith(token, pos):
                    pos += len(token)
                    return True
                return False
            block = stream.read(_CHUNK)
            if not block:
                return not token and pos == len(buf)
            buf, pos = buf[pos:] + block, 0

    _require(
        take("{") and take('"products"') and take(":") and take("["), "ожидался объект с products"
    )
    _require(not take("]"), "пустой каталог")
    while True:
        while True:
            try:
                obj, end = decoder.raw_decode(buf, pos)
                break
            except json.JSONDecodeError:
                block = stream.read(_CHUNK)
                _require(block and len(buf) - pos < _MAX_ITEM, "повреждён или оборван JSON")
                buf, pos = buf[pos:] + block, 0
        _require(isinstance(obj, dict) and end - pos <= _MAX_ITEM, "неверный объект товара")
        yield obj
        pos = end
        if take("]"):
            break
        _require(take(",") and not take("]"), "неверная граница товара")
    _require(take("}") and take(""), "неполный ответ или посторонние данные после products")


def _text(obj: dict, key: str) -> str:
    value = obj.get(key)
    _require(isinstance(value, str) and value.strip() and "\0" not in value, f"неверное поле {key}")
    return value


def _identifier(obj: dict, key: str) -> int:
    value = obj.get(key)
    _require(type(value) is int and value > 0, f"неверный {key}")
    return value


def _number(value: object, *, money: bool = False) -> Decimal:
    _require(
        isinstance(value, (str, Decimal, int)) and not isinstance(value, bool), "неверное число"
    )
    if isinstance(value, str):
        _require(re.fullmatch(r"-?\d+(?:\.\d+)?", value), "неверная запись числа")
    number = Decimal(value)
    _require(number.is_finite() and abs(number) < 10**16, "число вне диапазона")
    if money and abs(number - number.quantize(Decimal(".01"))) <= Decimal("1e-10"):
        # Двоичный хвост при выгрузке с точностью до копейки. Оригинал есть в raw_price.
        number = number.quantize(Decimal(".01"))
    _require(number.normalize().as_tuple().exponent >= -8, "слишком много знаков после запятой")
    return number.normalize()


def _stocks(items: list) -> list:
    stores = {}
    for item in items:
        key = _identifier(item, "warehouseId")
        qty = _number(item.get("availableQuantity"))
        _require(qty >= 0, "отрицательный остаток")
        store = dict(
            warehouseId=key,
            warehouseName=_text(item, "warehouseName"),
            availableQuantity=format(qty, "f"),
        )
        _require(stores.setdefault(key, store) == store, f"конфликт склада {key}")
    return [stores[k] for k in sorted(stores)]


def _prices(item: dict) -> list:
    rates = {}
    for price in item["prices"]:
        key = _text(price, "priceType")
        _require(key in {"retail", "personal", "moc"} and "price" in price, "неверный тариф")
        raw = price["price"]
        amount = None if raw is None else format(_number(raw, money=True), "f")
        rate = dict(
            priceType=key,
            priceTypeName=_text(price, "priceTypeName"),
            priceTypeNameShort=_text(price, "priceTypeNameShort"),
            price=amount,
            raw_price=str(raw) if raw is not None else None,
            currency="RUB",
        )
        _require(rates.setdefault(key, rate) == rate, "противоречивый дубль тарифа")
    retail = item["price"]
    amount = None if retail is None else format(_number(retail, money=True), "f")
    _require(amount == rates.get("retail", {}).get("price"), "расхождение price и retail")
    return [rates[k] for k in sorted(rates)]


def _single(props: dict, name: str) -> str | None:
    values = props.get(name, set())
    return next(iter(values)) if len(values) == 1 else None


def _row(item: dict, index: int) -> dict:
    _require(set(item) == set(FIELDS), "ожидались семь полей товара")
    key = str(_identifier(item, "id"))
    for name in ("warehouseStocks", "prices", "properties"):
        _require(
            isinstance(item[name], list) and all(isinstance(p, dict) for p in item[name]),
            f"неверный массив {name}",
        )
    sku, title = _text(item, "productSku"), _text(item, "name")
    props = {}
    for p in item["properties"]:
        props.setdefault(_text(p, "name").strip(), set()).add(_text(p, "value").strip())
    unit = _single(props, "Единица измерения")
    brand = _single(props, "Торговая марка")
    if "Торговая марка" not in props and re.search(r"\bLD\b", f"{title} {sku}", re.I):
        brand = "LD"
    kind = _single(props, "Тип продукта")
    confirmed = brand == "LD" and (
        (unit == "шт" and kind in _PIECES)
        or (unit == "м" and kind == "Труба армированная" and "LD FORS" in title.upper())
    )
    step = _single(props, "Кратность заказа")
    if "Кратность заказа" in props:
        _require(step and _number(step) > 0, "ошибочная кратность заказа")
    stocks = _stocks(item["warehouseStocks"])
    terms = dict(
        ldrf=True,
        prices=_prices(item),
        warehouseStocks=stocks,
        product_unit=unit,
        unconfirmed_price_unit=not confirmed,
    )
    rates = tariffs(terms)
    selected = terms["selected"] = next(iter(rates), None)
    values = dict(
        article=sku,
        name=title,
        brand=brand,
        currency="RUB",
        vat_mode="unknown",
        unit=unit if confirmed else None,
        price_unit=unit if confirmed else None,
        price_quantity="1" if confirmed else None,
        order_increment=step,
        discount_included=selected == "personal",
        is_available_in_source=any(Decimal(s["availableQuantity"]) > 0 for s in stocks),
        price_flags={"listed_price": "numeric" if selected else "on_request"},
        listed_price=format(rates[selected], "f") if selected else None,
    )
    raw = {
        **item,
        "ldrf": True,
        "param": technical_parameters(item["properties"]),
        "source_terms": terms,
    }
    return dict(sheet="products", row=index, source_key=key, primary=True, values=values, raw=raw)


class SnapshotRows(DiskRows):
    serialize = str

    def __init__(self, directory: Path) -> None:
        super().__init__(directory)
        self.skus: dict[str, str] = {}
        self.frequency: Counter[str] = Counter()

    def __iter__(self) -> Iterator[dict]:
        for row in super().__iter__():
            if self.frequency[row["values"]["article"]] > 1:
                row["raw"]["ldrf_ambiguous_sku"] = True
            yield row


def _digest(row: dict) -> str:
    raw = row["raw"]
    stable = [
        row["values"],
        raw["source_terms"],
        sorted((p["name"], p["value"]) for p in raw["properties"]),
    ]
    return sha256(json.dumps(stable, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _count(row: dict, counts: Counter, stores: set) -> None:
    raw, values = row["raw"], row["values"]
    terms = raw["source_terms"]
    available = values["is_available_in_source"]
    counts["stock_rows"] += int(available)
    counts["priced_rows"] += int(bool(terms["selected"]))
    counts["active_priced"] += int(available and bool(terms["selected"]))
    counts["unknown_unit"] += int(terms["unconfirmed_price_unit"])
    counts["with_properties"] += int(bool(raw["properties"]))
    counts["property_count"] += len(raw["properties"])
    counts["selected_" + (terms["selected"] or "none")] += 1
    for p in terms["prices"]:
        if p["price"] is not None:
            counts["tariff_" + p["priceType"] if Decimal(p["price"]) > 0 else "nonpositive"] += 1
    stores.update(
        s["warehouseId"] for s in terms["warehouseStocks"] if Decimal(s["availableQuantity"]) > 0
    )


def parse_snapshot(path: Path) -> SourcePriceList:
    rows = SnapshotRows(path.parent)
    counts, digests, stores = Counter(), {}, set()
    index = 0
    try:
        with path.open(encoding="utf-8-sig") as src:
            for index, item in enumerate(_products(src), 1):
                row = _row(item, index)
                key, digest = row["source_key"], _digest(row)
                if key in digests:
                    _require(digests[key] == digest, f"конфликт id {key}")
                    continue
                digests[key] = digest
                sku = rows.skus[key] = item["productSku"]
                rows.frequency[sku] += 1
                _count(row, counts, stores)
                rows.append(row)
        total = len(digests)
        summary = dict(
            counts,
            product_rows=total,
            unique_items=total,
            repeat_rows=index - total,
            unique_skus=len(rows.frequency),
            duplicate_skus=sum(n > 1 for n in rows.frequency.values()),
            warehouse_ids=sorted(stores),
            unknown_vat=total,
            errors=0,
            file_format="json",
            semantic_sha256=sha256(json.dumps(digests, sort_keys=True).encode()).hexdigest(),
        )
        return SourcePriceList(None, rows, [], summary, [], VERSION)
    except BaseException as exc:
        rows.close()
        if isinstance(exc, SourceFormatError):
            raise SourceFormatError(f"Позиция {index or 1}. {exc}", 200) from None
        if isinstance(exc, (ValueError, TypeError, InvalidOperation, RecursionError)):
            raise SourceFormatError("ЛД · неверный формат данных", 200) from None
        raise
