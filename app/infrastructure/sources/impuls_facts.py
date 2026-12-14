# app/infrastructure/sources/impuls_facts.py
"""Разбор явных обозначений инженерной номенклатуры в персональном прайсе."""

import re
from collections.abc import Iterator

from app.domain.catalog_text import literal_facts
from app.domain.xlsx_profile import normalize_unit

_BRANDS = (
    "Wester",
    "Акватек",
    "VALFEX",
    "NIXIEGEL",
    "DIXIS",
    "MUT",
    "Gappo",
    "Grundfos",
    "Clack",
    "Runxin",
    "Проматик",
    "Saniplastica",
    "ENERGOFLEX",
    "ENERGOFLOOR",
    "ITAP",
    "Sanha",
    "WATERSTRY",
    "AQUASEGMENTUM",
    "Canature",
)
_BRAND = re.compile(r"(?<!\w)(" + "|".join(map(re.escape, _BRANDS)) + r")(?!\w)", re.I)
_SPELLINGS = {brand.casefold(): brand for brand in _BRANDS}
_NUM = r"\d+(?:[.,]\d+)?"
_UNIT = r"м[²2]|м|л|шт|кг"
_BASIS = re.compile(rf"(?:\(\s*1\s*({_UNIT})\.?\s*\)|(?:цена\s+)?за\s+1\s*({_UNIT})\b)", re.I)
_PACK = re.compile(
    rf"(?:в\s+упаковке|бухта|мешок)\s*(?:{_NUM}\s*кг\s*/\s*)?({_NUM})\s*({_UNIT})(?!\w)"
    rf"|({_NUM})\s*({_UNIT})\s*/\s*(?:мешок|упаковк\w*)"
    rf"|({_NUM})\s*(L)\s*/\s*bag\b"
    r"|\(\s*(\d{2,}|[2-9])\s*(шт)\.?\s*\)",
    re.I,
)
_INCH = r'(?<![\w/])(\d+(?:\s+\d+)?/\d+|\d+)\s*["″”]'
_VARIANT = re.compile(
    r"\bтип\s+\d+\b|\b(?:optima|standard)\b|\(карт\.\)|\b(?:с|без) поплавк\w*|\bкомплект гаек\s+\d+",
    re.I,
)


def brand_of(name: str, groups: list[str], article: str | None) -> str | None:
    primary = name
    # Марка насоса или совместимого агрегата не обозначает марку всей сборки.
    primary = re.split(
        r"[, ](?:[сc]\s+|и\s+)?насосом\b|\s+для\s+(?:насосов|клапанов|баков)\s|\s+на основе\s",
        primary,
        maxsplit=1,
        flags=re.I,
    )[0]
    for label in [primary, article or "", *reversed(groups)]:
        brands = {_SPELLINGS[m[1].casefold()] for m in _BRAND.finditer(label)}
        if len(brands) == 1:
            return brands.pop()
        if brands:
            return None
    return None


def sale_terms(name: str) -> tuple[str | None, str | None, str | None]:
    basis, package = _BASIS.search(name), _PACK.search(name)
    unit = (
        normalize_unit(next(v for v in basis.groups() if v).replace("м2", "м²")) if basis else None
    )
    if not package:
        return unit, None, None
    count, content = (v for v in package.groups() if v)
    content = "л" if content.lower() == "l" else normalize_unit(content.replace("м2", "м²"))
    return unit, count.replace(",", "."), content


def equipment_facts(name: str) -> Iterator[tuple[str, str, str | None]]:
    def find(pattern: str) -> re.Match | None:
        return re.search(pattern, name, re.I)

    def number(label: str, pattern: str, unit: str | None = None):
        if match := find(pattern):
            yield label, match[1].replace(",", "."), unit

    if find(r"^радиатор\b"):
        yield "Тип изделия", "радиатор", None
        if find(r"биметаллическ"):
            yield "Материал", "биметалл", None
        yield from number("Количество секций", r"(\d+)\s*сек\b", "шт")
        yield from number(
            "Межосевое расстояние",
            r"(?:межосевое\s+|биметаллический\s+)(\d{3,4})(?=\s*(?:мм|,\s*\d+\s*сек))",
            "мм",
        )
    if find(r"^водонагреватель\b"):
        yield "Тип изделия", "водонагреватель", None
        if find(r"косвенного нагрева"):
            yield "Тип нагрева", "косвенный", None
        if find(r"со змеевиком"):
            yield "Конструкция теплообменника", "змеевик", None
        if match := find(r"(?:без|с)\s+отв(?:\.|ерсти\w*)\s+под\s+ТЭН"):
            yield "Исполнение", match[0], None
    if find(r"^клапан\s+баланс"):
        yield "Тип изделия", "балансировочный клапан", None
    if find(r"^группа быстрого монтажа"):
        yield "Тип изделия", "группа быстрого монтажа", None
        if match := find(r"прям(?:ая подача|ой подачи)"):
            yield "Исполнение", match[0], None
        if match := find(
            r"без насоса|насосом циркуляционным\s+\S+(?:\s+UPSO\s+[\d-]+(?:\s+180)?)?"
        ):
            yield "Комплектация", match[0], None
    if match := find(r"^бак\s+(мембранный|расширительный|для душа)"):
        yield "Тип изделия", match[0], None
    if find(r"гвс\s+и\s+гелиосистем"):
        yield "Назначение", "ГВС и гелиосистемы", None
    if find(r"к/ф из нерж"):
        yield "Материал фланца", "нержавеющая сталь (контрфланец)", None
    if find(r"^мембрана\b"):
        yield "Тип изделия", "мембрана", None
        if find(r"проходная"):
            yield "Проходная мембрана", "да", None
        yield from number("Объем бака", rf"для баков\s+({_NUM})\s*л\b", "л")
    yield from number("Диаметр горловины", rf"горловин\w*\s+диаметром\s+({_NUM})\s*мм", "мм")
    yield from number("Давление", rf"(?<![\d.,])({_NUM})\s*бар\b", "бар")
    yield from number("Номинальное давление", rf"\bPN\s*({_NUM})\b", "бар")
    yield from number("Условный проход", r"\b[DД][NУ]\s*(\d+)\b", "мм")
    yield from number("Пропускная способность Kvs", rf"\bKvs\s*({_NUM})", "м³/ч")
    if match := find(_INCH + r"\s*(ВР|НР)\b|\b(ВР|НР)\s*" + _INCH):
        thread, direction = (match[1], match[2]) if match[1] else (match[4], match[3])
        yield "Резьба", thread + "″ " + direction.upper(), None
    if find(r"^труба\b"):
        yield "Тип изделия", "труба", None
        yield from number(
            "Диаметр трубы", rf"(?:\bPP-R\s+|\s)({_NUM})\s*(?=PN|\s*[xх×]\s*\d)", "мм"
        )
        yield from number("Толщина стенки", rf"\d+\s*[xх×]\s*({_NUM})(?:\s*мм)?", "мм")
        if match := find(r"армирован\w*\s+(стекловолокн\w*|алюмини\w*)"):
            yield "Армирование", match[1], None
    if find(r"^трубка\s+ENERGOFLEX\b"):
        if match := find(r"\b(\d+)/(\d+)-(\d+)\b"):
            yield "Диаметр трубы", match[1], "мм"
            yield "Толщина теплоизоляции", match[2], "мм"
            yield "Длина", match[3], "м"
    if find(r"^(?:бак|[её]мкость)\b"):
        if match := find(r"(?<!\d)(\d{2,5})\s*[xх×]\s*(\d{2,5})\s*[xх×]\s*(\d{2,5})(?!\d)"):
            yield "Размеры", "×".join(match.groups()), None
        if match := find(r"(с|без)\s+поплавк\w*"):
            yield "Поплавок", "да" if match[1].lower() == "с" else "нет", None
    if match := find(r"^насос\s+([а-яё-]+)"):
        yield "Тип изделия", match[0], None
        yield from number("Напор", rf"\bнапор\s*[:=]?\s*({_NUM})\s*м\b", "м")
        yield from number("Производительность", rf"({_NUM})\s*м[³3]\s*/\s*ч", "м³/ч")
    if match := find(r"^(картридж|фильтр)\s+([а-яё-]+)"):
        if match[2].casefold() not in {"из", "для", "с"}:
            yield "Тип изделия", match[0], None
        yield from number("Степень фильтрации", rf"({_NUM})\s*мкм", "мкм")
        if match := find(r"из\s+(вспененного полипропилена|активированного угля)"):
            yield "Фильтрующий материал", match[1], None
    if match := find(r"\bфр\.\s*(\d+(?:[.,]\d+)?\s*[-–]\s*\d+(?:[.,]\d+)?)\s*мм"):
        yield "Фракция", match[1], "мм"


def describe_item(values: dict, raw: dict, terms: dict) -> None:
    name, article = values["name"], values.get("article")
    brand = brand_of(name, values["category_path"], article)
    values["brand"] = brand
    values["mpn"] = article if article and article.casefold() not in _SPELLINGS else None
    if variant := _VARIANT.findall(name):
        values["variant"] = ", ".join(variant)
    unit, count, content = sale_terms(name)
    if unit:
        values.update(unit=unit, price_unit=unit, price_quantity="1")
    if count:
        values["pack_quantity"] = count
        terms.update(pack_informational=True, pack_unit=content)
    facts = [
        (f["name"], f["value"], f.get("unit"))
        for f in literal_facts(name)
        if not (f["name"] == "Объем" and (unit or name.lower().startswith("мембрана")))
    ]
    facts.extend(equipment_facts(name))
    if brand:
        facts.append(("Бренд", brand, None))
    if (
        article
        and values["mpn"]
        and article.casefold() in name.casefold()
        and re.search(r"\d", article)
        and re.search(r"[A-Za-zА-Яа-я]", article)
    ):
        facts.append(("Модель", article, None))
    if count:
        if content == "л":
            facts.append(("Объем упаковки", count, content))
        elif content in {"шт", "шт."}:
            facts.append(("Количество в упаковке", count, "шт"))
        else:
            facts.append(("Упаковка", f"{count} {content}", None))
    raw["param"] = [
        {"name": label, "value": val, "unit": unit} for label, val, unit in dict.fromkeys(facts)
    ]
