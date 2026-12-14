# app/infrastructure/sources/impuls.py
"""Персональная выгрузка 1С ТД Импульс с двумя ценами и курсами из шапки."""

import re
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.infrastructure.sources.generic import GenericParser
from app.infrastructure.sources.impuls_facts import describe_item
from app.infrastructure.sources.santech.rules import prices

VERSION = "impuls-personal-xlsx-v1"
_COLUMNS = {
    "item_code": "Код",
    "article": "Артикул",
    "name": "Номенклатура",
    "original_price": "Цена персональная (вал)",
    "purchase_price": "Цена персональная (руб)",
}
_CENT = Decimal("0.01")


def document_terms(lines: list) -> dict:
    terms = {}
    rates = {"RUB": "1"}
    for row in lines:
        cells = [str(v).strip() for v in row if v is not None and str(v).strip()]
        if not cells:
            continue
        lead = cells[0]
        if stamp := re.fullmatch(
            r"Персональный прайс на\s+(\d{2}\.\d{2}\.\d{4}\s+\d{1,2}:\d{2}:\d{2})", lead, re.I
        ):
            terms["price_timestamp"] = datetime.strptime(stamp[1], "%d.%m.%Y %H:%M:%S").isoformat()
        elif lead.casefold() in {"контрагент:", "договор:"} and len(cells) == 2:
            terms["personal_recipient" if lead.casefold() == "контрагент:" else "contract_name"] = (
                cells[1]
            )
        elif lead.casefold().startswith("курсы валют:"):
            for code, value in re.findall(r"\b([A-Z]{3})\s+(\d+(?:[.,]\d+)?)", " ".join(cells)):
                rate = Decimal(value.replace(",", "."))
                if rate <= 0 or (code in rates and Decimal(rates[code]) != rate):
                    raise SourceFormatError("В шапке прайса указаны противоречивые курсы")
                rates[code] = str(rate)
    if set(terms) != {"price_timestamp", "personal_recipient", "contract_name"} or len(rates) == 1:
        raise SourceFormatError(
            "Не найдены дата, получатель, договор или курсы персонального прайса"
        )
    return {**terms, "price_date": terms["price_timestamp"][:10], "exchange_rates": rates}


def amount(raw: str | None) -> Decimal | None:
    value, status = prices(raw)
    if status == "invalid":
        raise SourceFormatError("Некорректная исходная цена в персональном прайсе")
    if value is None:
        return None
    number = Decimal(value)
    # Excel хранит десятичные цены как двоичные числа. Удаляем лишь шум представления.
    cents = number.quantize(_CENT)
    return cents if abs(number - cents) < Decimal("0.00000001") else number


def original_currency(original: Decimal | None, rubles: Decimal | None, rates: dict) -> str | None:
    if original is None or rubles is None or original <= 0 or rubles <= 0:
        return None
    # Обе показанные суммы округлены до сотых, включая исходную сумму до конвертации.
    matches = [
        code
        for code, raw in rates.items()
        if abs(original * (rate := Decimal(raw)) - rubles) <= (rate + 1) * _CENT / 2
    ]
    return matches[0] if len(matches) == 1 else None


class ImpulsParser(GenericParser):
    def parse_configured(self, path: Path, config: dict, checkpoint: Callable) -> SourcePriceList:
        layout = {
            **config,
            "sheet": "TDSheet",
            "columns": _COLUMNS,
            "column_positions": dict(zip(_COLUMNS, ("A", "D", "F", "I", "J"), strict=True)),
            "key_field": "item_code",
            "categories": {
                "mode": "hierarchical_rows",
                "name_field": "name",
                "level_method": "outline",
                "group_row_rule": {
                    "required_fields": ["name"],
                    "empty_fields": list(_COLUMNS.keys() - {"name"}),
                },
            },
            "commercial": {"currency": "RUB", "vat_mode": "unknown"},
            "pricing": {"purchase_price_field": "purchase_price"},
        }
        return super().parse_configured(path, layout, checkpoint)

    def read_selected(self, selected: list, config: dict, checkpoint: Callable) -> SourcePriceList:
        _, _, header, lines = selected[0]
        common = document_terms(lines[: header.first - 1])
        parsed = super().read_selected(selected, config, checkpoint)
        distribution: Counter = Counter()
        formatted = 0
        for row in parsed.rows:
            raw, values = row["raw"], row["values"]
            original, rub = amount(raw.get("original_price")), amount(raw.get("purchase_price"))
            if not raw.get("purchase_price"):
                raise SourceFormatError(
                    f"{row['sheet']}:{row['row']}: отсутствует рублёвая цена или её статус"
                )
            currency = original_currency(original, rub, common["exchange_rates"])
            distribution[currency or "unknown"] += 1
            terms = {
                **common,
                "original_price": str(original) if original is not None else None,
                "original_currency": currency,
                "exchange_rate": common["exchange_rates"].get(currency),
                "rub_price": str(rub) if rub is not None else None,
                "price_labels": {"listed_price": "Персональная цена"},
            }
            values["listed_price"] = values["purchase_price"] = terms["rub_price"]
            raw["source_terms"] = terms
            describe_item(values, raw, terms)
            formatted += "article" in raw.get("excel_identifiers", {})
        counts = {
            **parsed.counts,
            "original_currencies": dict(distribution),
            "formatted_articles": formatted,
            **common,
        }
        return SourcePriceList(
            datetime.fromisoformat(common["price_timestamp"]).date(),
            parsed.rows,
            parsed.groups,
            counts,
            parsed.issues,
            VERSION,
        )
