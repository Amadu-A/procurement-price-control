# app/domain/specification_quantities.py
"""Единица продажи, ценовая база и округление партий для одной строки спецификации."""

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from app.domain.pricing import commercial_quantity, informational_pack
from app.domain.xlsx_profile import header_key, normalize_unit

ONE = Decimal(1)
_PACKS = {
    "упак.": "упак.",
    "уп": "упак.",
    "уп.": "упак.",
    "упаковка": "упак.",
    "бухта": "бухта",
    "бухт.": "бухта",
    "бобина": "бобина",
    "боб.": "бобина",
    "бобины": "бобина",
    "бобина (бухта)": "бобина",
    "катушка": "катушка",
    "короб": "коробка",
    "коробка": "коробка",
    "кор.": "коробка",
    "пачка": "пачка",
    "рул.": "рулон",
    "рулон": "рулон",
}
# Принимаем явно указанное содержимое упаковки, а не габариты или произвольные числа в названии.
_CONTENT = re.compile(
    r"(?<!\w)(бобина(?:\s*\(бухта\))?|бобины|боб\.|бухта|бухт\.|катушка|рулон|рул\.|упаковка|упак\.?|коробка|короб|пачка)\s*"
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
    if header_key(name) in {"кв м", "кв метр", "квадратный метр"}:
        return "м²"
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


_HARDWARE = re.compile(r"\b(?:шайб[аы]|болт[ы]?|гайк[аи]|винт[ы]?)\b", re.I)


def mass_pack(offer: dict) -> str | None:
    """У крепежа в XML единица «шт» может обозначать целый пакет, продаваемый по массе."""
    name = str(offer.get("original_name") or "")
    if not _HARDWARE.search(name):
        return None
    params = parameters(offer)
    masses = {
        display(n) + " " + unit(p.get("unit"))
        for p in params.get("фасовка", []) + params.get("масса фасовки", [])
        if unit(p.get("unit")) in {"кг", "г"} and (n := number(p["value"]))
    }
    if not masses:
        return None
    if not (
        any(unit(p["value"]) in {"кг", "г"} for p in params.get("тип фасовки", []))
        or re.search(r"\b\d+(?:[.,]\d+)?\s*кг\b", name, re.I)
    ):
        return None
    return "упак. " + " / ".join(sorted(masses))


def package(
    offer: dict, params: dict, price_unit: str, requested: str
) -> tuple[str, Decimal | None, str]:
    if requested == "шт." and (price_unit == "шт." or price_unit in _PACKS.values()):
        mass = mass_pack(offer)
        name = str(offer.get("original_name") or "")
        if _HARDWARE.search(name) and re.search(r"(?:примерно|около|≈|~)\s*\d+\s*шт", name, re.I):
            raise PriceUnavailable(
                "В упаковке указано примерное количество штук. Пересчёт не подтверждён."
            )
        if mass:
            if not offer.get("pack_quantity") and not any(
                unit(p.get("unit")) == "шт." and number(p.get("value"))
                for p in params.get("количество в упаковке", [])
            ):
                raise PriceUnavailable(
                    f"Фасовка {mass}. Не подтверждено точное количество штук для пересчёта."
                )
            price_unit = "упак."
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
    name = str(offer.get("original_name") or "")
    measured = requested == "м" and re.search(
        r"\b(?:металлорукав|рукав металлический|кабель|провод|трос|шланг)\b", name, re.I
    )
    piece_or_pack = price_unit in {"шт.", *_PACKS.values()} or _CONTENT.fullmatch(price_unit)
    if measured and piece_or_pack:
        for label in (
            "количество в бухте",
            "длина бобины",
            "длина бухты",
            "длина изделия",
            "длина",
            "длина металлорукава",
            "длина намотки",
        ):
            for field in params.get(label, []):
                if unit(field.get("unit")) == "м":
                    counts.add((number(field["value"]), "м"))
        # Только самостоятельная длина товара в метрах, без габаритов и кодов.
        for m in re.finditer(
            r"(?<![\w.,×хx/–—-])(\d+(?:[.,]\d+)?)\s*м(?:етр(?:а|ов)?)?(?![\w²³/])", name, re.I
        ):
            if re.search(
                r"(?:габарит\w*|упаковки|диаметр\w*|радиус\w*|высот\w*|глубин\w*|ширин\w*|расстояни\w*|до|от|[×хx/–—-]|\bили)\s*[:=]?\s*$",
                name[: m.start()],
                re.I,
            ):
                raise PriceUnavailable(
                    "Назначение длины или вариант намотки в описании не подтверждены"
                )
            counts.add((number(m[1]), "м"))
        if counts and not kinds:
            kinds.add("бухта")
    if (
        requested in {"кг", "г", "л"}
        and piece_or_pack
        and re.search(r"\b(?:эмаль|краска|грунтовка)\b", name, re.I)
    ):
        for field in params.get("вес нетто" if requested != "л" else "объём", []) + params.get(
            "фасовка", []
        ):
            if unit(field.get("unit")) == requested:
                counts.add((number(field["value"]), requested))
        if counts and not kinds:
            kinds.add("упак.")
    if (
        requested == "шт."
        and price_unit in {"шт.", "упак."}
        and _HARDWARE.search(name)
        and not mass_pack(offer)
    ):
        # Фасовка в штуках и количество в наименовании подтверждают продажу набора.
        for field in params.get("фасовка", []) + params.get("количество в упаковке", []):
            size = number(field["value"])
            if (
                size
                and unit(field.get("unit")) == "шт."
                and re.search(r"(?<![\w.,])" + re.escape(display(size)) + r"\s*шт\b", name, re.I)
            ):
                counts.add((size, "шт."))
                kinds.add("упак.")
    if len(kinds) > 1 and kinds <= {"бобина", "бухта", "катушка"}:
        kinds = {price_unit if price_unit in kinds else "бобина" if "бобина" in kinds else "бухта"}
    kind = next(iter(kinds)) if len(kinds) == 1 else ""
    for key in ("количество в упаковке", "длина в бухте", "длина намотки", "длина кабеля в бухте"):
        for field in params.get(key, []):
            if unit(field.get("unit")):
                counts.add((number(field["value"]), unit(field["unit"])))
    if kind in {"бобина", "катушка", "бухта", "рулон"}:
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


def documented_package(wanted, requested, quoted, basis, offer, terms):
    """Использует подтверждённое содержимое и исходную цену упаковки конкретного предложения."""
    data = terms.get("package_conversion") or {}
    size = number(data.get("quantity"))
    kind, content = unit(data.get("unit")), unit(data.get("content_unit"))
    piece = number(terms.get("piece_length_m"))
    if requested == "шт." and quoted == "м" and piece:
        bought = commercial_quantity(wanted, {"order_increment": ONE})
        check_stock(offer, bought * piece)
        return OrderUnits(
            requested, bought, piece, bought, bought - wanted, piece / basis, None, True
        )
    if not size or not kind or not content:
        return None
    if requested == kind and quoted == content:
        # Покупатель явно запросил упаковки. В исходной единице доступна также покупка без округления.
        bought = commercial_quantity(
            wanted * size, {**offer, "pack_quantity": size, "source_terms": {}}
        )
        count = bought / size
        check_stock(offer, bought)
        factor = size / basis
        package_price, listed = number(data.get("price")), number(offer.get("listed_price"))
        if package_price and listed:
            factor = package_price / listed
        return OrderUnits(kind, count, size, count, count - wanted, factor, None, True)
    if requested == content and quoted == kind:
        count = commercial_quantity(
            wanted / size, {**offer, "pack_quantity": ONE, "source_terms": {}}
        )
        check_stock(offer, count)
        return OrderUnits(
            kind,
            count,
            size,
            count * size,
            count * size - wanted,
            ONE / basis,
            f"Цена за целую упаковку по {display(size)} {content}.",
            True,
        )
    return None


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
    terms = offer.get("source_terms") or {}
    block = re.search(
        r"\b(?:блок|лист|набор)\s+по\s+([1-9]\d*)\s*шт\b",
        str(offer.get("original_name") or ""),
        re.I,
    )
    if (
        block
        and int(block[1]) > 1
        and requested == quoted == "шт."
        and not (
            terms.get("package_conversion")
            or basis == int(block[1])
            or number(offer.get("pack_quantity")) == int(block[1])
        )
    ):
        raise PriceUnavailable(
            f"Блок по {block[1]} шт. Не подтверждено, за что указана цена — за блок или за штуку и возможна ли поштучная продажа."
        )
    if (
        requested == "шт."
        and quoted == "м"
        and terms.get("pack_informational")
        and not terms.get("piece_length_m")
    ):
        # Для уже принятых цилиндров длина изделия известна и без кратности коробки.
        if all(
            len(items := params.get(key, [])) == 1 and items[0]["value"] == value
            for key, value in (("товарная линейка", "K-ROCK"), ("тип изделия", "Цилиндры"))
        ):
            lengths = params.get("длина", [])
            if (
                len(lengths) == 1
                and lengths[0].get("unit") == "м"
                and number(lengths[0]["value"]) == ONE
            ):
                terms = {**terms, "piece_length_m": ONE}
    if (
        requested == "м"
        and quoted == "шт."
        and re.search(
            r"\b(?:(?:din|дин)[ -]?рейка|рейка (?:din|дин)|кабель[ -]?канал|короб кабельный)\b",
            str(offer.get("original_name") or ""),
            re.I,
        )
    ):
        # Основание пересчёта — длина самого изделия. Не используем упаковочные габариты и код L.
        lengths = set()
        for field in params.get("длина рейки", []) + params.get("длина", []):
            length = number(field["value"])
            if length and field.get("unit") in {"мм", "м"}:
                lengths.add(length / 1000 if field["unit"] == "мм" else length)
        if len(lengths) > 1:
            raise PriceUnavailable("Длины отрезка в источнике противоречат друг другу")
        if lengths and not (offer.get("pack_quantity") or terms.get("package_conversion")):
            size = next(iter(lengths))
            count = commercial_quantity(wanted / size, {**offer, "pack_quantity": ONE})
            check_stock(offer, count)
            return OrderUnits(
                "шт.",
                count,
                size,
                count * size,
                count * size - wanted,
                ONE / basis,
                f"Цена за отрезок {display(size)} м. Проверьте раскрой.",
                True,
            )
    if requested != quoted and (terms.get("package_conversion") or terms.get("piece_length_m")):
        converted = documented_package(wanted, requested, quoted, basis, offer, terms)
        if converted is not None:
            return converted
    informational = informational_pack(offer)
    if requested == quoted and (
        informational or (quoted == "м" and not offer.get("pack_quantity"))
    ):
        return same_units(wanted, requested, offer, basis, pack_step=None)
    if informational:
        raise PriceUnavailable("Количество в упаковке указано справочно, пересчёт не подтверждён")
    kind, size, content = package(offer, params, quoted, requested)
    if (
        offer.get("source_kind") == "openapi"
        and not catalog_unit
        and not kind
        and not offer.get("pack_quantity")
        and quoted == requested == content == "шт."
        and basis == ONE
        and size
        and size > ONE
        and re.search(
            r"(?<![\w.,])" + re.escape(display(size)) + r"\s*шт\b",
            str(offer.get("original_name") or ""),
            re.I,
        )
    ):
        # В каталоге указано содержимое набора, но API не уточняет смысл одной «Штуки».
        raise PriceUnavailable(
            f"В названии и параметрах указано {display(size)} шт. "
            "Не подтверждено, за что указана цена API — за одну штуку или за упаковку."
        )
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
    terms = offer.get("source_terms") or {}
    if (
        offer.get("available_quantity") is not None
        and count > offer["available_quantity"]
        and not (terms.get("vi_products") and terms.get("order"))
    ):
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
