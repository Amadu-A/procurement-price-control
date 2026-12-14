# app/infrastructure/sources/ld_pride.py
"""Закупочная и розничная цены и геометрия латунных фитингов из XLS LD Pride."""

import re
from collections import Counter
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

from app.application.source_ports import SourceFormatError
from app.domain.ld_fittings import ld_source_key
from app.infrastructure.sources.generic import GenericParser, product_row
from app.infrastructure.sources.matrix_book import cents, finish, grids, money

VERSION = "ld-pride-xls-v1"
GROUPS = {
    "Ниппель": "Ниппели",
    "Муфта": "Муфты",
    "Штуцер": "Штуцеры",
    "Тройник": "Тройники",
    "Угол": "Углы",
    "Футорка": "Футорки",
    "Сгон": "Сгоны",
    "Заглушка": "Заглушки",
    "Переход": "Переходы",
    "Контргайка": "Контргайки",
    "Пробка": "Пробки",
}
_PORTS = ("Первое присоединение", "Второе присоединение", "Третье присоединение")
_DNS = ("Первый условный проход", "Второй условный проход", "Третий условный проход")
_DN = re.compile(r"\bDN\s*(\d+(?:\s*[xх×]\s*\d+)*)", re.I)
_THREAD = re.compile(r'(\d+\s+\d+/\d+|\d+/\d+|\d+)\s*["”″]\s*(ВР|НР)?', re.I)
_MAKER = "ООО «ЛД ПРАЙД»"
_PACKS = {
    "LD.65.506.32": (12, "https://www.f58.ru/products/mufta_1_14_vnvn_lat_ld_pride"),
    "LD.65.529.50x40": (18, "https://www.f58.ru/products/futorka_2__1_12_narvn_lat_ld_pride"),
}


def describe(name: str, article: str):
    kind = name.split()[0].capitalize()
    lower = name.casefold().replace("ё", "е")
    if kind not in GROUPS or "латун" not in lower:
        raise SourceFormatError(f"{article}: не распознаны тип или материал фитинга")
    path = ["Фитинги", "Фитинги латунные резьбовые", GROUPS[kind]]
    facts = {
        "Тип изделия": kind,
        "Бренд": "LD",
        "Товарная линейка": "LD Pride",
        "Производитель": _MAKER,
        "Материал корпуса": "Латунь",
        "Техническое обозначение": article,
        "Единица измерения": "шт",
    }
    units = {}
    if "никел" in lower:
        facts["Покрытие"] = "Никелированное"
    packed = "в упаковке" in lower
    if packed:
        facts["Упаковка"] = "Индивидуальная"
    if "прокладк" in lower:
        facts["Наличие прокладки"] = "Да"
    forms = {
        "разъемн": "разъёмный",
        "углов": "угловой",
        "переходн": "переходной",
        "американк": "американка",
    }
    execution = [label for stem, label in forms.items() if stem in lower]
    if execution:
        facts["Исполнение"] = ", ".join(execution)
    if angle := re.search(r"(\d+)\s*(?:гр\b|°)", name, re.I):
        facts["Угол поворота"], units["Угол поворота"] = angle[1], "град"
    dims = re.split(r"\s*[xх×]\s*", m[1], flags=re.I) if (m := _DN.search(name)) else []
    hose = re.search(r"Дн\s*(\d+)\s*[xх×]", name, re.I)
    ports = list(_THREAD.finditer(name))
    if not ports or not (dims or hose):
        raise SourceFormatError(f"{article}: не распознаны диаметры или дюймовая резьба")
    sizes = [" ".join(p[1].split()) + "″" for p in ports]
    genders = [g.upper() for g in re.findall(r"(?:ВР|НР)(?![а-я])", name, re.I)]
    count = {"Тройник": 3, "Контргайка": 1, "Пробка": 1, "Заглушка": 1}.get(kind, 2)
    if len(dims) > 1:
        facts["Типоразмер"] = "×".join(dims)
        for label, value in zip(_DNS, dims, strict=False):
            facts[label], units[label] = value, "мм"
    elif dims:
        facts["Условный проход"] = dims[0]
    facts["Количество присоединений"] = str(count)
    facts["Тип присоединения"] = "Резьбовое" if not hose else "Штуцер под шланг / резьба"
    if hose:
        facts["Наружный диаметр штуцера"], units["Наружный диаметр штуцера"] = hose[1], "мм"
        facts["Первое присоединение"] = f"Под шланг {hose[1]} мм"
    threaded = count - int(bool(hose))
    if len(sizes) == 1:
        sizes *= threaded
    if len(genders) == 1:
        genders *= threaded
    if len(sizes) != threaded or (genders and len(genders) != threaded):
        raise SourceFormatError(f"{article}: не установлено соответствие размеров и резьбы")
    if genders:
        facts["Тип резьбы"] = "/".join(genders)
    for i, size in enumerate(sizes):
        gender = {"ВР": "Внутренняя резьба", "НР": "Наружная резьба"}.get(
            genders[i] if genders else "", "Резьба"
        )
        facts[_PORTS[i + int(bool(hose))]] = f"{gender} {size}"
    if hose:
        facts["Присоединительная резьба"] = " ".join([sizes[0], *genders])
    identity = dict(
        brand="LD",
        manufacturer=_MAKER,
        series="LD Pride",
        execution=facts.get("Исполнение"),
        variant=facts.get("Покрытие"),
        kit=", ".join(
            x
            for x in (
                facts.get("Упаковка"),
                "с прокладкой" if "Наличие прокладки" in facts else None,
            )
            if x
        )
        or None,
        technical_characteristics="; ".join(
            [
                kind,
                "латунь",
                *(facts[k] for k in _PORTS if k in facts),
                "DN" + "×".join(dims) if dims else f"Дн{hose[1]}",
            ]
        ),
    )
    params = [dict(name=k, value=v, unit=units.get(k)) for k, v in facts.items()]
    return path, identity, params, packed


class LdPrideParser(GenericParser):
    def read_book(self, book, archive, config, checkpoint):
        sheets = list(grids(book, archive, self.settings, checkpoint))
        if len(sheets) != 1:
            raise SourceFormatError("Для LD Pride ожидается один товарный лист")
        grid = sheets[0]
        headers = [
            r
            for r in range(1, min(128, grid.height) + 1)
            if grid.text(r, "B", direct=True).casefold() == "номенклатура"
        ]
        if len(headers) != 1:
            raise SourceFormatError("Не определена шапка XLS LD Pride")
        header = headers[0]
        heading = grid.text(header, "D")
        discount = re.fullmatch(r"Латунь\s+(\d+(?:[.,]\d+)?)\s*%", heading, re.I)
        if (
            not discount
            or grid.text(header, "C").casefold() != "артикул"
            or grid.text(header, "E").casefold() != "розничные"
        ):
            raise SourceFormatError("Не распознаны ценовые колонки LD Pride")
        dates = {
            m[1]
            for n in range(1, header)
            if (
                m := re.fullmatch(
                    r"Цены указаны на\s+(\d{2}\.\d{2}\.\d{4})", grid.text(n, "B"), re.I
                )
            )
        }
        if len(dates) != 1:
            raise SourceFormatError("Не определена дата действия прайса LD Pride")
        day = datetime.strptime(dates.pop(), "%d.%m.%Y").date()
        percent = Decimal(discount[1].replace(",", "."))
        if not 0 <= percent < 100:
            raise SourceFormatError("Некорректный процент в шапке закупочной цены")
        rows = []
        stats = Counter()
        for n in range(header + 1, grid.height + 1):
            name, article = grid.text(n, "B", direct=True), grid.val(n, "C", direct=True)
            if not any(grid.val(n, c, direct=True) is not None for c in "BCDE"):
                continue
            if (
                not name
                or not isinstance(article, str)
                or not re.fullmatch(r"LD\.\d+(?:\.[\w×-]+)+", article.strip(), re.I)
            ):
                raise SourceFormatError(
                    f"{grid.title}:{n}: отсутствуют наименование или полный артикул"
                )
            article = article.strip()
            purchase, retail = (money(grid.val(n, c, direct=True)) for c in "DE")
            if min(purchase, retail) <= 0:
                raise SourceFormatError(
                    f"{article}: ожидаются положительные закупочная и розничная цены"
                )
            path, identity, params, packed = describe(name, article)
            terms = dict(
                price_date=day.isoformat(),
                purchase_column=heading,
                currency_origin="Рублёвые розничные цены официального каталога LD",
                personal_price_without_recipient=True,
                individual_packaging=packed,
                price_labels={"listed_price": "Закупочная цена", "retail_price": "Розничная цена"},
            )
            raw = dict(
                name=name,
                article=article,
                mpn=article,
                **identity,
                unit="шт",
                price_unit="шт",
                price_quantity="1",
                currency="RUB",
                vat_mode="unknown",
                purchase_price=str(purchase),
                retail_price=str(retail),
            )
            row = product_row(raw, {}, grid.title, n, chosen="purchase_price")
            key = ld_source_key(article)
            row["source_key"] = key
            row["values"].update(category_path=path, discount_included=True)
            suffix = re.search(r"\((\d+)\)\s*$", name)
            if suffix:
                terms["parenthetical_quantity"] = suffix[1]
                stats["parenthetical"] += 1
                if key in _PACKS and int(suffix[1]) == _PACKS[key][0]:
                    row["values"]["pack_quantity"] = suffix[1]
                    terms.update(pack_informational=True, pack_evidence=_PACKS[key][1])
            delta = purchase - Decimal(cents(retail * (1 - percent / 100)))
            terms["observed_difference"] = str(delta)
            row["raw"].update(param=params, source_terms=terms, category_origin="По наименованию")
            rows.append(row)
            stats["packed"] += packed
            stats["nickel"] += any(p["name"] == "Покрытие" for p in params)
            stats["gaskets"] += any(p["name"] == "Наличие прокладки" for p in params)
            stats["discount_matches"] += delta == 0
        doc = finish(rows, VERSION, checkpoint, dict(stats), [])
        return replace(doc, price_date=day)
