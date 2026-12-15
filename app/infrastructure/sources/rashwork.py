# app/infrastructure/sources/rashwork.py
"""Два профиля ручных книг РАШВОРК с проверкой валюты, формул и исходных условий."""

import re
from collections import Counter
from decimal import Decimal, InvalidOperation

from openpyxl import load_workbook

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.domain.specification_prices import money
from app.domain.xlsx_profile import header_key
from app.infrastructure.sources.generic import GenericParser, product_row
from app.infrastructure.sources.matrix_book import decimal, formula
from app.infrastructure.sources.rashwork_facts import (
    DN,
    TYPE,
    article,
    brand,
    designation,
    technical,
)
from app.infrastructure.sources.santech.rules import dates, identifier
from app.infrastructure.sources.xlsx_structure import HEADER_ROWS, structure

COMPARISON = "rashwork_comparison"
CATALOG = "rashwork_catalog"
VERSION = "rashwork-v2"
CENT = Decimal("0.01")


def divisor(cell, prefix):
    match = re.fullmatch(prefix + r"/(1(?:[.]\d+)?)", str(cell.value).upper().replace(" ", ""))
    if not match:
        raise ValueError(f"Не подтверждена налоговая база {cell.coordinate}")
    return Decimal(match[1])


def catalog_prices(c, cached, n, rate, day, title, *, compact=False):
    """В сокращённом прайсе база каждой суммы берётся из своей колонки CNY."""
    d, e, pct, g, h = (decimal(c[i].value, c[i].coordinate) for i in range(3, 8))
    if rate <= 0 or pct > 100 or (not compact and decimal(c[11].value, "курс L") != rate):
        raise ValueError("Расхождение курса или некорректная скидка")
    m_prefix = rf"=(?:\(E{n}\*L{n}\)|E{n}\*L{n})"
    n_prefix = rf"=J{n}"
    tax = Decimal("1.22") if compact else divisor(c[12], m_prefix)
    if not compact and divisor(c[13], n_prefix) != tax:
        raise ValueError("Разные налоговые ставки в M и N")
    factor = 1 - pct / 100
    if abs(g - d * factor) > CENT or abs(h - e * factor) > CENT:
        raise ValueError("Исходные цены CNY расходятся со скидкой")
    if any(abs(a * tax - b) > CENT * (1 + tax) / 2 for a, b in ((d, e), (g, h))):
        raise ValueError("Цены CNY расходятся со ставкой НДС")
    if compact:
        if min(d, e, g, h) <= 0 or any(cell.value is not None for cell in c[11:14]):
            raise ValueError("Не подтверждены цены или формат сокращённого прайса")
        gross = str(money(h * rate))
        if c[9].value is not None:
            formula(c[9], h * rate, rf"=H{n}\*\$K\$4", cached[9])
        retail_net, net = str(money(d * rate)), str(money(g * rate))
    else:
        gross = formula(c[9], h * rate, rf"=H{n}\*\$K\$4", cached[9])
        retail_net = formula(c[12], e * rate / tax, m_prefix + r"/1(?:[.]\d+)?", cached[12])
        net = formula(c[13], h * rate / tax, n_prefix + r"/1(?:[.]\d+)?", cached[13])
    raw = {
        "price_with_vat": gross,
        "price_without_vat": net,
        "retail_price": str(money(e * rate)),
        "vat_rate": str((tax - 1) * 100),
        "vat_mode": "included",
    }
    terms = {
        "currency": "CNY",
        "rub_per_cny": str(rate),
        "retail_without_vat": str(d),
        "retail_with_vat": str(e),
        "purchase_without_vat": str(g),
        "purchase_with_vat": str(h),
        "retail_without_vat_rub": retail_net,
        "discount_percent": str(pct),
        "price_date": day.isoformat(),
        "document": title,
    }
    if compact:
        terms["vat_rate_source"] = "Подтверждена по розничным и закупочным ценам CNY (D/E, G/H)"
    return raw, terms


def comparison_prices(c, cached, n):
    retail, fraction = decimal(c[7].value, "розница"), decimal(c[8].value, "скидка")
    if fraction > 1:
        raise ValueError("Скидка должна быть долей от нуля до единицы")
    expected = retail * (1 - fraction)
    listed = formula(c[9], expected, rf"=H{n}-(?:\(H{n}\*I{n}\)|H{n}\*I{n})", cached[9])
    return {"listed_price": listed, "retail_price": str(money(retail))}, {
        "currency": "RUB",
        "retail": str(retail),
        "purchase": str(expected),
        "discount_percent": str(fraction * 100),
    }


class RashworkParser(GenericParser):
    def read_book(self, book, archive, config, checkpoint):
        main = config["parser"] == CATALOG
        sheet_name = "Лист_1" if main else "Лист1"
        if len(book.worksheets) > self.settings.upload_max_sheets or sheet_name not in book:
            raise SourceFormatError(f"Не найден товарный лист {sheet_name}")
        sheet = book[sheet_name]
        shape = structure(archive, sheet, self.settings, checkpoint, outlines=main)
        cols = 14 if main else 10
        if shape.width < (11 if main else cols):
            raise SourceFormatError("В книге отсутствуют колонки профиля РАШВОРК")
        rows, groups, stack, issues = [], [], [], []
        merged = {m.top for m in shape.merges if m.left == 2 and m.right == 3 and m.top == m.bottom}
        day, rate, title, previous = None, None, "", None
        header = 0
        compact = False
        keys = set()
        cached_book = load_workbook(
            archive.filename, read_only=True, data_only=True, keep_links=False
        )
        try:
            limits = {"max_row": shape.rows, "max_col": cols}
            cached_rows = cached_book[sheet_name].iter_rows(**limits, values_only=True)
            for n, (cells, cached) in enumerate(
                zip(sheet.iter_rows(**limits), cached_rows, strict=True), 1
            ):
                vals = [c.value for c in cells]
                if n % 128 == 0:
                    checkpoint(n, shape.rows)
                if not header:
                    labels = [header_key(v) if v is not None else "" for v in vals]
                    if main:
                        if labels[:3] == ["код", "артикул", "наименование"]:
                            if labels[3:8] != [
                                header_key(s)
                                for s in (
                                    "Розница без НДС (CNY)",
                                    "Розница с НДС (CNY)",
                                    "Скидка",
                                    "Итого цена БЕЗ НДС (CNY)",
                                    "Итого цена с НДС (CNY)",
                                )
                            ]:
                                raise ValueError("Неизвестные колонки цен CNY")
                            if not title or day is None or n != 4:
                                raise ValueError("Отсутствуют заголовок, дата или курс в K4")
                            rate = decimal(vals[10], "курс K4")
                            compact = labels[9] == header_key("Цена Руб/CNY")
                            if not compact and shape.width < 14:
                                raise ValueError("Неизвестный формат рублёвых колонок")
                            header = n
                        elif vals[1] and re.search(r"цены\s+на", str(vals[1]), re.I):
                            found = dates(vals[1])
                            if len(found) == 1:
                                day = found.pop()
                        elif vals[1] and not title:
                            title = str(vals[1])
                    elif labels[2:5] == ["артикул", "наименование", "диаметр"] and labels[8:10] == [
                        "скидка",
                        "цена со скидкой",
                    ]:
                        header = n
                    if n > HEADER_ROWS:
                        raise ValueError("Не найдена шапка прайса")
                    continue
                if (
                    main
                    and vals[1]
                    and vals[0] is None
                    and not vals[2]
                    and (n in merged or (not any(vals[3:8]) and vals[9] is None))
                ):
                    level = shape.outlines.get(n, 0)
                    while stack and stack[-1][0] >= level:
                        stack.pop()
                    stack.append((level, str(vals[1]).strip()))
                    path = [v for _, v in stack]
                    groups.append(
                        {
                            "kind": "category",
                            "sheet": sheet_name,
                            "row": n,
                            "level": len(path),
                            "path": path,
                            "codes": [None] * len(path),
                        }
                    )
                    continue
                if not any(v is not None for v in vals[:10]) or (
                    not main and vals[2:5] == [2, 3, 4]
                ):
                    continue
                if any(c.data_type in {"f", "e"} for c in cells[: 8 if main else 9]):
                    raise ValueError("Формула или ошибка в исходных значениях товара")
                if main and (vals[0] is None or not str(vals[0]).strip()):
                    raise ValueError("Отсутствует код товара")
                name = vals[2 if main else 3]
                if not isinstance(name, str) or not name.strip():
                    raise ValueError("Отсутствует наименование")
                maker = brand(name)
                path = [v for _, v in stack]
                if main:
                    key = identifier(cells[0])
                    displayed = article(value) if (value := identifier(cells[1])) else None
                    own = displayed or None
                    # Артикулы исполнений редуктора могут уточняться при неизменной модели.
                    if name.casefold().startswith("редуктор четвертьоборотный"):
                        own = designation(name) or own
                    prices, terms = catalog_prices(
                        cells, cached, n, rate, day, title, compact=compact
                    )
                else:
                    own = designation(name)
                    if not own or not maker:
                        raise ValueError("Не распознано собственное обозначение изделия")
                    key = f"{maker}:{own}"
                    prices, terms = comparison_prices(cells, cached, n)
                params, warnings, variant = technical(
                    name, path, own, maker, *([] if main else vals[4:7])
                )
                facts = {p["name"]: p["value"] for p in params}
                if not main:
                    pair = (facts.get(TYPE), facts.get(DN))
                    if vals[2]:
                        displayed = article(vals[2])
                        previous = (maker, pair, displayed)
                    elif previous and previous[:2] == ("ПЛЕСК", pair) and maker == "РАШВОРК":
                        displayed = previous[2]
                        previous = None
                    else:
                        displayed = own
                        previous = None
                if key in keys:
                    raise ValueError(f"Повтор собственного кода предложения {key}")
                keys.add(key)
                raw = {
                    "name": name,
                    "article": displayed,
                    "mpn": own,
                    "brand": maker,
                    "unit": "компл"
                    if main and facts.get(TYPE) == "Комплект сигнализаторов"
                    else "шт",
                    "currency": "RUB",
                    **prices,
                }
                if main:
                    raw.update(sku=key, variant=variant or None)
                    if not displayed and facts.get("Модель"):
                        raw["model"] = facts["Модель"]
                    if any(w.get("field") == DN and "article" in w for w in warnings):
                        message = "DN не совпадает с артикулом. Цена требует подтверждения"
                        terms.update(
                            unconfirmed_price=True,
                            price_status_label=message,
                            price_labels={"price_with_vat": message, "price_without_vat": message},
                        )
                chosen = "price_with_vat" if main else "listed_price"
                row = product_row(raw, config, sheet_name, n, chosen)
                row["source_key"] = key
                if main:
                    # Отдельные признаки исполнения могут быть только в заголовке группы.
                    attributes = (
                        "Тип управления",
                        "Исполнение под привод",
                        "Номинальное давление фланцев",
                        "Сигнализаторы конечных положений",
                    )
                    execution = ", ".join(
                        f"{label} {facts[label]}" for label in attributes if label in facts
                    )
                    if execution:
                        row["values"]["execution"] = execution
                row["values"].update(category_path=path, discount_included=True)
                row["raw"].update(
                    param=params,
                    hidden=n in shape.hidden_rows,
                    source_terms=terms,
                    diagnostics=warnings,
                    source_cells={
                        c.column_letter: str(c.value) for c in cells if c.value is not None
                    },
                    formula_cache={
                        cells[i].column_letter: str(cached[i])
                        for i in ((9, 12, 13) if main else (9,))
                        if cached[i] is not None
                    },
                )
                row["pricing"]["item_discount_percent"] = terms["discount_percent"]
                row["pricing"]["vat_by_field"] = {
                    "retail_price": {
                        "vat_mode": row["values"].get("vat_mode") or "unknown",
                        "vat_rate": row["values"].get("vat_rate"),
                    }
                }
                issues.extend({"row": n, **w} for w in warnings)
                rows.append(row)
        except (ValueError, InvalidOperation) as exc:
            raise SourceFormatError(f"{sheet_name}:{n}: {exc}") from exc
        finally:
            cached_book.close()
        if not rows:
            raise SourceFormatError("В прайсе РАШВОРК не найдены товары")
        checkpoint(shape.rows, shape.rows)
        counts = {
            "product_rows": len(rows),
            "unique_items": len(keys),
            "repeat_rows": 0,
            "priced_rows": len(rows),
            "purchase_prices": len(rows),
            "retail_prices": len(rows),
            "hidden_rows": sum(r["raw"]["hidden"] for r in rows),
            "extracted_parameters": sum(len(r["raw"]["param"]) for r in rows),
            "unconfirmed_prices": sum(
                bool(r["raw"]["source_terms"].get("unconfirmed_price")) for r in rows
            ),
            "rub_formulas": sum(
                "J" in r["raw"]["source_cells"] and r["raw"]["source_cells"]["J"].startswith("=")
                for r in rows
            )
            if main
            else 0,
            "categories": len(groups),
            "category_levels": dict(Counter(str(g["level"]) for g in groups)),
            "categorized_rows": sum(bool(r["values"]["category_path"]) for r in rows),
            "max_category_depth": max((g["level"] for g in groups), default=0),
            "warnings": len(issues),
            "errors": 0,
        }
        return SourcePriceList(day, rows, groups, counts, issues, VERSION)
