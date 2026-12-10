# app/domain/specification_quantities.py
"""Единица продажи, ценовая база и округление партий для одной строки спецификации."""

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from app.domain.pricing import commercial_quantity
from app.domain.xlsx_profile import header_key, normalize_unit

ONE = Decimal(1)
_PACKS = {
    "упак.": "упак.",
    "уп": "упак.",
    "уп.": "упак.",
    "упаковка": "упак.",
    "бухта": "бухта",
    "бухт.": "бухта",
    "короб": "коробка",
    "коробка": "коробка",
    "кор.": "коробка",
    "пачка": "пачка",
    "рул.": "рулон",
    "рулон": "рулон",
}
# Принимаем явно указанное содержимое упаковки, а не габариты или произвольные числа в названии.
_CONTENT = re.compile(
    r"(?<!\w)(бухта|рулон|упаковка|упак\.?|коробка|короб|пачка)\s*"
    r"(?:[:(]\s*|по\s+)?(\d+(?:[.,]\d+)?)\s*(шт(?:ук[аи]?)?\.?|м(?:етр(?:а|ов)?)?|кг)(?![\w²³])",
    re.I,
)


class PriceUnavailable(ValueError):
    """Подтверждённых коммерческих данных недостаточно для этой строки."""


def number(value) -> Decimal | None:
    try:
        value = Decimal(str(value).replace(" ", "").replace(",", "."))
        return value if value.is_finite() and 0 < value <= Decimal("1e16") else None
    except (InvalidOperation, ValueError):
        return None


def display(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def unit(value) -> str:
    name = normalize_unit(str(value or "")).casefold()
    if header_key(name) in {
        "м",
        "п м",
        "пм",
        "м п",
        "мп",
        "пог м",
        "погонный метр",
        "метр",
        "метра",
        "метров",
    }:
        return "м"
    if header_key(name) in {"шт", "штука", "штук", "штуки"}:
        return "шт."
    return _PACKS.get(name, name)


@dataclass(frozen=True)
class OrderUnits:
    label: str
    quantity: Decimal
    pack: Decimal | None
    actual: Decimal
    surplus: Decimal
    price_factor: Decimal
    note: str | None
    converted: bool


def parameters(offer: dict) -> dict[str, list]:
    result = {}
    for field in offer.get("catalog_parameters") or []:
        if isinstance(field, dict) and field.get("name") and field.get("value"):
            result.setdefault(str(field["name"]).casefold().strip(), []).append(field)
    return result


def package(offer: dict, params: dict, price_unit: str) -> tuple[str, Decimal | None, str]:
    kinds = {
        unit(f["value"]) for f in params.get("упаковка", []) if unit(f["value"]) in _PACKS.values()
    }
    counts = set()
    if price_unit in _PACKS.values():
        kinds.add(price_unit)
    for name in (offer.get("price_unit"), offer.get("original_name")):
        description = str(name or "")
        for m in _CONTENT.finditer(description):
            if re.match(r"\s*(?:или|[/–—-])\s*\d", description[m.end() :], re.I):
                raise PriceUnavailable("В описании указаны альтернативные размеры упаковки")
            kinds.add(unit(m[1]))
            counts.add((number(m[2]), unit(m[3])))
    kind = next(iter(kinds)) if len(kinds) == 1 else ""
    for key in ("количество в упаковке", "длина в бухте", "длина намотки", "длина кабеля в бухте"):
        for field in params.get(key, []):
            if unit(field.get("unit")):
                counts.add((number(field["value"]), unit(field["unit"])))
    if kind in {"бухта", "рулон"}:
        for field in params.get("длина", []):
            if unit(field.get("unit")) == "м":
                counts.add((number(field["value"]), "м"))
    structured = number(offer.get("pack_quantity"))
    product_unit = unit(offer.get("source_unit") or offer.get("product_unit") or price_unit)
    if structured:
        if counts and any(n != structured for n, _ in counts):
            raise PriceUnavailable("Размер упаковки в коммерческих данных и описании различается")
        if not counts and product_unit and product_unit not in _PACKS.values():
            counts.add((structured, product_unit))
    if len(kinds) > 1 or len(counts) > 1:
        raise PriceUnavailable("У поставщика указаны несовместимые варианты упаковки")
    size, content = next(iter(counts), (structured, ""))
    if size is not None and size.normalize().as_tuple().exponent < -8:
        raise PriceUnavailable("Размер упаковки выходит за точность коммерческого учёта")
    return kind, size, content


def order_units(row: dict, offer: dict, *, catalog_unit: bool = False) -> OrderUnits:
    wanted = number(row["quantity"])
    requested = unit(row["unit"])
    if not wanted or not requested:
        raise PriceUnavailable("Не указана единица или положительное количество спецификации")
    params = parameters(offer)
    xml_units = {unit(p["value"]) for p in params.get("unit", [])}
    xml_unit = next(iter(xml_units)) if len(xml_units) == 1 else ""
    quoted = unit(offer.get("price_unit"))
    basis = number(offer.get("price_quantity"))
    if not quoted and xml_unit and catalog_unit:
        quoted, basis = xml_unit, ONE
    if not quoted or not basis:
        raise PriceUnavailable(
            "Не подтверждена единица цены или количество, за которое указана цена"
        )
    kind, size, content = package(offer, params, quoted)
    label = _CONTENT.fullmatch(quoted.rstrip(")"))
    pack_price = unit(label[1]) if label else quoted
    container = kind and pack_price in {kind, "шт."}
    legacy = bool(
        pack_price == kind
        and size
        and basis == size
        and unit(offer.get("source_unit") or offer.get("product_unit")) == content
    )
    if container and (
        requested == kind or (requested == "шт." and content != "шт." and quoted == "шт.")
    ):
        if legacy:
            bought = commercial_quantity(wanted * size, {**offer, "pack_quantity": size})
            check_stock(offer, bought)
            count = bought / size
            note = "Количество увеличено до допустимой партии." if count > wanted else None
            return OrderUnits(requested, count, size, count, count - wanted, ONE, note, False)
        return same_units(wanted, requested, offer, basis, pack_step=ONE, size=size)
    if container and not size:
        raise PriceUnavailable(f"Не подтверждён размер упаковки «{kind}» в единицах «{requested}»")
    if size and (kind or offer.get("pack_quantity")) and requested == content:
        label = f"{kind or 'упак.'} ({display(size)} {content})"
        if container:
            # У прежних прайсов цена упаковки могла быть выражена за N единиц содержимого.
            factor = ONE if legacy else ONE / basis
            if legacy:
                bought = commercial_quantity(wanted, {**offer, "pack_quantity": size})
                count = bought / size
                stock_used = bought
            else:
                terms = {**offer, "pack_quantity": ONE}
                count = commercial_quantity(wanted / size, terms)
                stock_used = count
        elif quoted == content:
            factor = size / basis
            bought = commercial_quantity(wanted, {**offer, "pack_quantity": size})
            count = bought / size
            stock_used = bought
        else:
            raise PriceUnavailable(
                f"Единица цены «{quoted}» не соответствует содержимому упаковки «{content}»"
            )
        check_stock(offer, stock_used)
        actual = count * size
        return OrderUnits(
            label,
            count,
            size,
            actual,
            actual - wanted,
            factor,
            f"Продажа целыми упаковками по {display(size)} {content}.",
            True,
        )
    if quoted != requested:
        if kind or quoted in _PACKS.values():
            raise PriceUnavailable(
                f"Не подтверждён пересчёт упаковки «{kind or quoted}» в «{requested}»"
            )
        raise PriceUnavailable(
            f"Несовместимые единицы: поставщик — «{quoted}», спецификация — «{requested}»"
        )
    return same_units(wanted, requested, offer, basis, pack_step=offer.get("pack_quantity"))


def check_stock(offer: dict, count: Decimal) -> None:
    if offer.get("available_quantity") is not None and count > offer["available_quantity"]:
        raise PriceUnavailable("Остатка поставщика недостаточно для необходимой партии")


def same_units(wanted, requested, offer, basis, *, pack_step, size=None):
    terms = {**offer, "pack_quantity": pack_step}
    bought = commercial_quantity(wanted, terms)
    check_stock(offer, bought)
    note = (
        "Количество увеличено до минимальной партии или кратности заказа."
        if bought > wanted
        else None
    )
    return OrderUnits(requested, bought, size, bought, bought - wanted, ONE / basis, note, False)
