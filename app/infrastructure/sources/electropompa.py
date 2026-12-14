# app/infrastructure/sources/electropompa.py
"""Мультибрендовый прайс Электропомпы. Валюта и налоговый режим относятся к ячейке."""

import re
from collections import Counter, defaultdict

from app.application.source_ports import SourceFormatError
from app.domain.characteristics import key
from app.infrastructure.sources.generic import GenericParser, product_row
from app.infrastructure.sources.matrix_book import cents, decimal, grids
from app.infrastructure.sources.pump_facts import dated, electric, equipment

FLAGS = (
    ("vortex", "Тип рабочего колеса", "VORTEX"),
    ("двухканальным", "Тип рабочего колеса", "Двухканальное"),
    ("открытым канальным", "Тип рабочего колеса", "Открытое канальное"),
    ("с канальным", "Тип рабочего колеса", "Канальное"),
    ("полуоткрытым", "Тип рабочего колеса", "Полуоткрытое"),
    ("рубашкой охлаждения", "Рубашка охлаждения", "Да"),
    ("режущим механизмом", "Наличие измельчителя", "Да"),
    ("мокрый ротор", "Тип ротора", "Мокрый"),
    ("частотником", "Частотный преобразователь", "Да"),
    ("сдвоенный", "Сдвоенный", "Да"),
    ("ин-лайн", "Исполнение", "Линейный"),
    ("многоступенчат", "Конструкция", "Многоступенчатый"),
    ("горизонтальн", "Ориентация", "Горизонтальная"),
    ("вертикальн", "Ориентация", "Вертикальная"),
    ("сухой установки", "Способ установки", "Сухая"),
)


def currency(fmt: str) -> str:
    possible = [
        iso for marker, iso in (("€", "EUR"), ("[$$-", "USD"), ("₽", "RUB")) if marker in fmt
    ]
    if len(possible) != 1:
        raise ValueError("неоднозначная валюта в формате ячейки")
    return possible[0]


def tariffs(grid, n, counts, warnings):
    prices = {}
    terms = dict(
        unconfirmed_client_prices=True,
        price_labels={
            "price_with_vat": "Акционная цена для клиента с НДС",
            "retail_price": "Розничная цена",
        },
        vat_by_field={"retail_price": "unknown", "price_with_vat": "included"},
        currency_by_field={},
        formats={},
    )
    for col, field in (("F", "retail_price"), ("G", "price_with_vat")):
        cell = grid.cell(n, col, direct=True)
        if cell is None:
            continue
        terms["formats"][col] = cell.number_format
        if cell.data_type == "f":
            raise ValueError(f"{col}: вместо цены получена формула")
        if cell.data_type == "e":
            warnings.append(f"{col}: ошибка Excel {cell.value}")
            counts[str(cell.value)] += 1
            continue
        try:
            value = decimal(cell.value, col)
            if not value:
                raise ValueError(f"{col}: нулевая цена")
            iso = currency(cell.number_format)
        except ValueError as exc:
            warnings.append(f"{col}: {exc}")
            counts["price_errors"] += 1
            continue
        prices[field] = cents(value)
        terms["currency_by_field"][field] = iso
        counts[col + "_" + iso] += 1
    counts["both"] += len(prices) == 2
    counts["without_price"] += not prices
    return prices, terms


def classify(brand, group, category, article, full):
    accessory = key(group) == "coupling set"
    series = group.removesuffix(" серия") or None
    if group == "HF-HX":
        series = full.split()[0]
    if group == "COPMATTA" and full.startswith("COMPATTA"):
        series = "COMPATTA"
    if group == "Бытовые насосы":
        series = None
    kind = "Комплект подключения" if accessory else "Насос" if category else None
    unit = "компл." if accessory else "шт"
    facts = equipment(brand, None, series, kind, unit)
    offset = electric(facts, full)
    base = re.sub(r"\s+дв\.$", "", full[:offset].strip(" ,-/")) or full
    mpn = full
    if (
        brand == "PumpIran"
        and re.fullmatch(r"CST[ -]\d+/\d+", base)
        and set(facts.extra) == {"horsepower"}
    ):
        base = base.replace("-", " ")
        mpn = " ".join([base, *facts.identity.values(), facts.extra["horsepower"] + " HP"])
    facts.add("Модель", base)
    if dn := re.search(r"\bDN\s*(\d+)", full, re.I):
        facts.connection("DN" + dn[1], "мм")
    if ie := re.search(r"\bIE\d\b", full, re.I):
        facts.add("Класс энергоэффективности", ie[0].upper())
    if not accessory:
        category = key(category).replace("подгружной", "погружной").replace("режищим", "режущим")
        for part, label, value in FLAGS:
            if part in category:
                facts.add(label, value)
        if t := re.search(r"(\S+) насос", category):
            facts.add("Тип насоса", t[1].capitalize())
            kind = "Насос " + t[1]
            if "ступенчат" in category:
                kind = "Насос " + category.split(" насос")[0]
            if "ин-лайн" in category:
                kind += " линейный"
            if "сдвоенный" in category:
                kind += " сдвоенный"
        if brand == "DRENO":
            variants = re.findall(r"\b(?:EVO|EX|[MT]/G)\b", full, re.I)
            if article and article.endswith("EX") and "EX" not in variants:
                variants.append("EX")
            if variants:
                facts.add("Исполнение", " ".join(variants))
            if article:
                facts.identity["execution"] = article
    return facts, mpn, series, unit, kind


def read_item(grid, n, counts, issues):
    brand, group, category, code, full = (grid.text(n, c, direct=True) for c in "ABCDE")
    if not brand or not full:
        raise ValueError("нет бренда или обозначения")
    warnings = []
    prices, terms = tariffs(grid, n, counts, warnings)
    promo = "price_with_vat" in prices
    role = "price_with_vat" if promo else "retail_price"
    facts, mpn, series, unit, kind = classify(brand, group, category, code, full)
    name = " ".join(filter(None, [kind, brand, full]))
    if code.endswith("EX") and "EX" not in full:
        name += " EX"
    raw = dict(
        article=code or None,
        brand=brand,
        series=series,
        model=mpn,
        mpn=mpn,
        name=name,
        unit=unit,
        price_unit=unit,
        price_quantity="1",
        currency=terms["currency_by_field"].get(role),
        vat_mode="included" if promo else "unknown",
        **prices,
    )
    item = product_row(raw, {}, grid.title, n, chosen=role)
    item["pricing"].update(
        purchase_price_field=None, vat_by_field={"retail_price": {"vat_mode": "unknown"}}
    )
    if not promo:
        item["values"].update(
            listed_price=None, price_flags={"retail_price": "numeric" if prices else "invalid"}
        )
    item["source_key"] = "|".join((brand, code, mpn))
    item["values"].update(
        category_path=[s for s in (brand, group, category) if s], **facts.identity
    )
    item["raw"].update(
        sheet=grid.title,
        row=n,
        columns=grid.line(n),
        warnings=warnings,
        param=facts.params,
        needs_enrichment=bool(
            re.search("bluetooth|блютуз|gır|gir.ottone|ASIS304", full + " " + category, re.I)
        ),
        source_terms=terms,
    )
    for warning in warnings:
        issues.append(dict(sheet=grid.title, row=n, message=warning))
    return item


def consolidate(items, counts, issues):
    """Ошибочное наблюдение не затирает цену. При конфликте суммы остаются только в исходных данных."""

    def amounts(item):
        values = item["values"]
        currencies = item["raw"]["source_terms"]["currency_by_field"]
        return tuple((f, values[f], cur) for f, cur in sorted(currencies.items()))

    if len(items) == 1:
        return items
    valid = [r for r in items if amounts(r)]
    primary = valid[0] if valid else items[0]
    for r in items:
        r["primary"] = r is primary
    variants = sorted({amounts(r) for r in valid})
    if len(variants) > 1:
        counts["price_conflicts"] += 1
        display = " / ".join(
            " + ".join(f"{p} {iso}" for _, p, iso in variant) for variant in variants
        )
        message = "Расхождение цен: " + display
        for r in items:
            r["raw"]["source_terms"].update(conflicting_prices=variants, price_status_label=message)
            r["values"].update(
                retail_price=None, price_with_vat=None, price_flags={"retail_price": "invalid"}
            )
            issues.append(dict(sheet=r["sheet"], row=r["row"], message=message))
    elif len(valid) != len(items):
        counts["error_pairs"] += 1
    elif len({r["raw"]["columns"]["E"] for r in items}) > 1:
        counts["equivalent"] += 1
    else:
        counts["duplicates"] += 1
    return [primary, *(i for i in items if i is not primary)]


class ElectropompaParser(GenericParser):
    version = "electropompa-xlsx-v1"

    def read_book(self, book, archive, config, checkpoint):
        rows, issues = [], []
        by_key = defaultdict(list)
        counts = Counter()
        for grid in grids(book, archive, self.settings, checkpoint):
            headers = [key(grid.text(1, c)) for c in "ABCDEFG"]
            if (
                headers[:2] != ["бренд", "тип"]
                or not headers[2].startswith("классиф")
                or headers[3:5] != ["артикул", "модель"]
                or "розниц" not in headers[5]
                or not ("акция" in headers[6] and "с ндс" in headers[6])
            ):
                raise SourceFormatError(f"{grid.title}: не распознаны заголовки Электропомпы")
            for n in range(2, grid.height + 1):
                if not grid.line(n):
                    continue
                try:
                    item = read_item(grid, n, counts, issues)
                except ValueError as exc:
                    raise SourceFormatError(f"{grid.title}:{n}: {exc}") from exc
                by_key[item["source_key"]].append(item)
        for group in by_key.values():
            rows.extend(consolidate(group, counts, issues))
        return dated(
            rows, self.version, checkpoint, dict(counts, selective_enrichment=True), issues, config
        )
