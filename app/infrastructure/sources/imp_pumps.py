# app/infrastructure/sources/imp_pumps.py
"""Персональная книга ИМП ПАМПС РУС. Базовые суммы в EUR и RUB и закупка после скидки."""

import re
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation

from openpyxl import load_workbook

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.domain.catalog import json_value
from app.domain.characteristics import decimal_text
from app.domain.xlsx_profile import header_key, normalize_unit
from app.infrastructure.sources.generic import GenericParser, product_row
from app.infrastructure.sources.matrix_book import cents, decimal, finish, flat, formula
from app.infrastructure.sources.santech.rules import identifier
from app.infrastructure.sources.xlsx_structure import HEADER_ROWS, structure

VERSION = "imp-pumps-xlsx-v1"
BRAND = "IMP PUMPS"
PRICE_HEADER = re.compile(
    r"Цена с НДС\s*(\d{1,2}(?:[.,]\d+)?)\s*%,?\s*(?:ЕВРО|EUR)\s+с\s+(\d{2}\.\d{2}\.\d{4})\s*г?\.?",
    re.I,
)
ACCESSORIES = ("винтовое соединение", "коробка клеммная", "узел коннекторный")
SERIES = {
    "nmt",
    "nmtd",
    "san",
    "sanbasic",
    "sanmbasic",
    "ghn",
    "ghnd",
    "ghnm",
    "ghnbasic",
    "ghndbasic",
    "ghnmbasic",
    "ghnmdbasic",
    "cv",
    "pv",
    "cl",
    "ecl",
    "cld",
    "ecld",
    "bl",
    "bwj",
    "htp",
    "jet",
    "wqd",
    "wqk",
}
MEASURES = (
    ("Мощность", "кВт", r"kW|кВт"),
    ("Напряжение питания", "В", r"V|В"),
    ("Частота питающей сети", "Гц", r"Hz|Гц"),
)


@dataclass(frozen=True)
class Terms:
    day: date
    rate: Decimal
    discount: Decimal
    vat: Decimal
    rate_row: int
    discount_row: int

    def commercial(self) -> dict:
        return dict(
            price_date=self.day.isoformat(),
            original_currency="EUR",
            exchange_rate=decimal_text(self.rate),
            discount_percent=decimal_text(self.discount * 100),
            discount_basis="supplier_base",
            price_labels={
                "price_with_vat": "Закупочная цена с НДС",
                "price_without_vat": "Закупочная цена без НДС",
            },
        )


def parameters(header: list, labels: dict) -> Terms:
    fields = [header_key(value or "") for value in header]
    price = PRICE_HEADER.fullmatch(flat(header[3]))
    if (
        fields[:3] != ["артикул", "наименование", "единица измерения"]
        or fields[4:]
        != ["комментарии", "", "аналоги старых серий", "в рублях", "без ндс", "со скидкой"]
        or not price
        or labels.keys() != {"курс", "скидка"}
    ):
        raise ValueError("Не распознаны заголовки или условия индивидуального прайса IMP PUMPS")
    rn, rate = labels["курс"]
    dn, discount = labels["скидка"]
    if rate <= 0 or discount >= 1:
        raise ValueError("Нужны положительный курс и скидка меньше 100%")
    day, month, year = map(int, price[2].split("."))
    return Terms(date(year, month, day), rate, discount, decimal(price[1], "НДС"), rn, dn)


def amounts(cells, cached, n: int, terms: Terms) -> tuple[dict, dict, str]:
    """Проверяет все промежуточные суммы без округления до завершения расчёта."""
    base = cells[3].value
    metadata = terms.commercial()
    state = "priced"
    eur = None
    if not flat(base):
        state = "missing"
    elif flat(base).casefold() == "по запросу":
        state = "on_request"
    elif re.match(r"см\.?\s+акци", flat(base), re.I):
        state = "promotion"
    elif cells[3].data_type == "e":
        state = "invalid"
    else:
        eur = decimal(base, f"D{n}")
        metadata["original_price"] = decimal_text(eur)
        if not eur:
            state = "zero"

    if state != "priced":
        for col, value in zip("HIJ", cached[7:10], strict=True):
            if (
                value is not None
                and not str(value).startswith("#")
                and decimal(value, f"{col}{n}") != 0
            ):
                raise ValueError(f"{col}{n}: сумма противоречит отсутствию цены в D")
        return {"price_without_vat": None, "price_with_vat": None}, metadata, state

    factor = 1 + terms.vat / 100
    gross = eur * terms.rate
    net = gross / factor
    purchase = net * (1 - terms.discount)
    rate_ref, discount_ref = rf"\$?F\$?{terms.rate_row}", rf"\$?F\$?{terms.discount_row}"
    divisor = re.escape(decimal_text(factor)) + (r"0*" if terms.vat else r"(?:\.0+)?")
    checks = [
        (gross, rf"=D{n}\*{rate_ref}"),
        (net, rf"=H{n}/{divisor}"),
        (
            purchase,
            rf"=I{n}(?:-\(I{n}\*{discount_ref}\)|-I{n}\*{discount_ref}|\*\(1-{discount_ref}\))",
        ),
    ]
    base_gross, base_net, purchase_net = [
        formula(cells[i], expected, pattern, cached[i])
        for i, (expected, pattern) in enumerate(checks, 7)
    ]
    purchase_gross = cents(gross * (1 - terms.discount))
    if min(Decimal(purchase_net), Decimal(purchase_gross)) <= 0:
        raise ValueError("Закупочная цена округляется до нуля")
    metadata.update(base_with_vat_rub=base_gross, base_without_vat_rub=base_net)
    return dict(price_without_vat=purchase_net, price_with_vat=purchase_gross), metadata, state


def describe(name: str) -> tuple[list[str], dict, list[dict]]:
    """Учитывает только явные обозначения. Цифры внутри шифра насоса не задают единицы."""
    category = ["Насосное оборудование"]
    identity = {}
    params = []
    part = next((p for p in ACCESSORIES if name.casefold().startswith(p)), None)
    if part:
        category.extend(["Комплектующие", part.capitalize()])
        params.append(dict(name="Тип изделия", value=part.capitalize(), unit=None))
    elif (prefix := re.match(r"[a-z]+", name, re.I)) and prefix[0].lower() in SERIES:
        identity.update(series=prefix[0], model=name)
        category.extend(["Насосы", prefix[0]])
        params.append(dict(name="Тип изделия", value="Насос", unit=None))
    else:
        category.append(BRAND)
    for label, unit, pattern in MEASURES:
        found = re.findall(rf"(?<![\d.,])(\d+(?:[.,]\d+)?)\s*(?:{pattern})\b", name, re.I)
        if len(found) == 1:
            params.append(dict(name=label, value=found[0].replace(",", "."), unit=unit))
    return category, identity, params


def observation(cells, cached, sheet: str, n: int, terms: Terms, hidden: bool, counts: Counter):
    code = identifier(cells[0])
    name = flat(cells[1].value)
    unit = normalize_unit(flat(cells[2].value))
    if not code or not name or unit not in {"шт.", "компл."} or cells[0].data_type in {"e", "f"}:
        raise ValueError("Нужны артикул, название и единица поставки")
    code = code.strip()
    prices, metadata, state = amounts(cells, cached, n, terms)
    category, identity, params = describe(name)
    comment = flat(cells[4].value)
    old_code = identifier(cells[5])
    old_note = cells[6].value
    raw = dict(
        name=name,
        article=code,
        brand=BRAND,
        unit=unit,
        price_unit=unit,
        price_quantity="1",
        currency="RUB",
        vat_mode="excluded",
        vat_rate=decimal_text(terms.vat),
        delivery_terms=comment or None,
        **identity,
        **prices,
    )
    row = product_row(raw, {}, sheet, n, chosen="price_without_vat")
    row["source_key"] = code
    row["values"].update(category_path=category, discount_included=True, valid_from=terms.day)
    if state != "priced":
        status = state if state in {"on_request", "missing"} else "invalid"
        row["observed_prices"] = {k: status for k in prices}
        row["values"]["price_flags"] = row["observed_prices"].copy()
    row["pricing"]["item_discount_percent"] = metadata["discount_percent"]
    row["raw"].update(
        sheet=sheet,
        row=n,
        hidden=hidden,
        source_cells=json_value(dict(zip("ABCDEFGHIJ", (c.value for c in cells), strict=True))),
        formula_cache=json_value(dict(zip("HIJ", cached[7:], strict=True))),
        old_series_code=old_code,
        old_series_note=old_note,
        source_terms=metadata,
        price_state=state,
        param=params,
    )
    counts[state] += 1
    counts["hidden_rows"] += hidden
    counts["old_codes"] += bool(old_code)
    counts["old_notes"] += bool(old_note)
    counts["pieces" if unit == "шт." else "sets"] += 1
    counts["missing_caches"] += sum(
        cells[i].data_type == "f" and cached[i] is None for i in range(7, 10)
    )
    return row


class ImpPumpsParser(GenericParser):
    def read_book(self, book, archive, config, checkpoint) -> SourcePriceList:
        if len(book.worksheets) != 1:
            raise SourceFormatError("Ожидается один лист персонального прайса IMP PUMPS")
        sheet = book.worksheets[0]
        shape = structure(archive, sheet, self.settings, checkpoint)
        if shape.width < 10:
            raise SourceFormatError("Не найдены расчётные колонки IMP PUMPS")
        rows, labels, origin, counts = [], {}, {}, Counter()
        terms = None
        cached_book = load_workbook(
            archive.filename, read_only=True, data_only=True, keep_links=False
        )
        try:
            limits = dict(max_col=10, max_row=shape.rows)
            cache = cached_book.worksheets[0].iter_rows(**limits, values_only=True)
            for n, (cells, cached) in enumerate(
                zip(sheet.iter_rows(**limits), cache, strict=True), 1
            ):
                if n % 128 == 0:
                    checkpoint(n, shape.rows)
                values = [c.value for c in cells]
                if not any(flat(v) for v in values):
                    continue
                if terms is None:
                    if n > HEADER_ROWS:
                        raise ValueError("Не найдена шапка IMP PUMPS")
                    label = header_key(values[4] or "")
                    if label in {"курс", "скидка"}:
                        if label in labels:
                            raise ValueError("Повтор параметра прайса")
                        labels[label] = (n, decimal(values[5], f"F{n}"))
                        origin[f"F{n}"] = json_value(values[5])
                        if values[6] is not None:
                            origin[f"G{n}"] = json_value(values[6])
                    if header_key(values[0] or "") == "артикул":
                        terms = parameters(values, labels)
                        origin[f"D{n}"] = values[3]
                    continue
                if [flat(v) for v in values] == [str(i) for i in range(1, 11)]:
                    continue
                rows.append(
                    observation(
                        cells, cached, sheet.title, n, terms, n in shape.hidden_rows, counts
                    )
                )
        except (ValueError, InvalidOperation) as exc:
            raise SourceFormatError(f"{sheet.title}:{n}: {exc}") from exc
        finally:
            cached_book.close()
        if terms is None:
            raise SourceFormatError("Не распознана структура IMP PUMPS")
        extra = dict(
            counts,
            sheets=1,
            header_cells=origin,
            exchange_rate=str(terms.rate),
            vat_rate=str(terms.vat),
            discount_percent=decimal_text(terms.discount * 100),
        )
        doc = finish(rows, VERSION, checkpoint, extra, [])
        return replace(doc, price_date=terms.day)
