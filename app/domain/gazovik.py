# app/domain/gazovik.py
"""Название из собственной полосы и оценка по подтверждённому условию листа MADAS."""

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

_PAYMENT = re.compile(
    r"(?:Все )?цены указаны в евро с НДС[. ]+оплата в рублях по курсу ЦБ(?: РФ)? на момент оплаты\.?",
    re.I,
)


def title(group: str | None, name: str) -> str:
    heading = " ".join((group or "").split())
    if not heading or re.match(r"^(?:цена с НДС|наименование)\b", heading, re.I):
        return name
    if re.search(
        r"(?<!\w)" + re.escape(heading.casefold()) + r"(?!\w)", " ".join(name.split()).casefold()
    ):
        return name
    return f"{heading} {name}"


def payment(note: str | None) -> bool:
    return bool(_PAYMENT.fullmatch(" ".join((note or "").split())))


def confirmed(fields: dict, terms: dict) -> bool:
    return bool(
        fields.get("profile") == "gazovik"
        and fields.get("sheet", "").startswith("MADAS_")
        and fields.get("payment_cell")
        and fields.get("rule") == "CBR_EUR_PAYMENT"
        and payment(terms.get("payment_note"))
    )


def conversion(amount: Decimal, rate: dict | None, day: date) -> dict:
    """Кеш привязан к дню запроса ЦБ. Дата действия ответа в выходной может быть раньше."""
    rate = rate or {}
    try:
        effective = date.fromisoformat(rate["effective"])
        euro = Decimal(rate["eur"])
        if rate["day"] != day.isoformat() or effective > day or not euro.is_finite() or euro <= 0:
            raise ValueError
    except (TypeError, KeyError, ValueError, InvalidOperation):
        return {
            "error": f"Нет подтверждённого курса ЦБ на {day:%d.%m.%Y}. Оценка в рублях недоступна."
        }
    result = (amount * euro).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return dict(
        original=f"{amount:.2f}",
        currency="EUR",
        rate=str(euro),
        coefficient="1.00",
        effective=effective.isoformat(),
        day=day.isoformat(),
        rub=f"{result:.2f}",
        formula=(
            f"Оценка на {day:%d.%m.%Y} · {amount:.2f} EUR × {euro} ₽/EUR "
            f"(ЦБ с {effective:%d.%m.%Y}) = {result:.2f} ₽ с НДС."
        ),
    )


def evaluate(row: dict, day: date, rate: dict | None, prefix: str = "") -> dict:
    """Проекция при чтении. Цена в версии остаётся валютной."""
    fields = row.get("source_details") or {}
    terms = row.get(prefix + "source_terms") or {}
    if not confirmed(fields, terms) or row.get(prefix + "currency") != "EUR":
        return row
    amount = row.get(prefix + "listed_price")
    if amount is None or row.get(prefix + "price_status") != "numeric":
        return row
    if row.get(prefix + "vat_mode") != "included" or row.get(prefix + "price_with_vat") not in (
        None,
        amount,
    ):
        return row
    result = conversion(amount, rate, day)
    result["source"] = f"{fields['sheet']}!{fields['payment_cell']}"
    if paid := row.get("payment_date"):
        if isinstance(paid, date) and paid <= day:
            result["payment"] = conversion(amount, row.get("payment_rate"), paid)
    details = " ".join(
        filter(
            None,
            (
                result.get("formula") or result["error"],
                terms.get("payment_note"),
                terms.get("supplier_note"),
                result["source"],
            ),
        )
    )
    if result.get("payment"):
        details += " На дату оплаты — " + (
            result["payment"].get("formula") or result["payment"]["error"]
        )
    row = {**row, prefix + "source_terms": dict(terms, valuation=result, assessment=details)}
    if "rub" in result:
        for field in ("listed_price", "price_with_vat"):
            row[prefix + field] = Decimal(result["rub"])
        row[prefix + "currency"] = "RUB"
    return row
