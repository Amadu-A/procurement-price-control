# app/domain/currency.py
"""Подтверждённые правила оценки. Исходная версия предложения неизменна."""

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from zoneinfo import ZoneInfo

from app.domain import gazovik

KIPA = {"kipa_equipment": "kipa_xlsx", "kipa_grandfar_pumps": "grandfar_xlsx"}


MOSCOW = ZoneInfo("Europe/Moscow")


def today() -> date:
    return datetime.now(MOSCOW).date()


def convert(
    amount: Decimal,
    code: str,
    snapshot: dict | None,
    day: date,
    coefficient: Decimal = Decimal("1.00"),
    *,
    gross: bool = True,
) -> dict:
    """Снимок содержит рубли за единицу. Номинал учтён один раз при чтении ЦБ."""
    data = snapshot or {}
    fields = (data.get("rates") or {}).get(code)
    if fields is None and code == "EUR" and "rates" not in data:
        fields = dict(unit=data.get("eur"), effective=data.get("effective"), url=data.get("url"))
    result = dict(
        original=f"{amount:.2f}",
        currency=code,
        coefficient=str(coefficient),
        day=day.isoformat(),
        vat_mode="included" if gross else "excluded",
    )
    try:
        effective = date.fromisoformat(fields["effective"])
        unit = Decimal(fields["unit"])
        if (
            data["day"] != day.isoformat()
            or effective > day
            or not unit.is_finite()
            or unit <= 0
            or not amount.is_finite()
            or amount <= 0
        ):
            raise ValueError
        with localcontext() as ctx:
            ctx.prec = 64
            rub = (amount * unit * coefficient).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if rub <= 0:
            raise ValueError
    except (TypeError, KeyError, ValueError, InvalidOperation):
        return dict(
            result,
            error=f"Нет подтверждённого курса {code} ЦБ РФ на {day:%d.%m.%Y}. Оценка в рублях недоступна.",
        )
    return dict(
        result,
        rate=str(unit),
        effective=effective.isoformat(),
        url=fields.get("url"),
        nominal=fields.get("nominal"),
        raw=fields.get("raw"),
        rub=f"{rub:.2f}",
        formula=(
            f"Оценка на {day:%d.%m.%Y} · {amount:.2f} {code} × {unit} ₽/{code} "
            f"× {coefficient} (ЦБ с {effective:%d.%m.%Y}) = {rub:.2f} ₽ "
            f"{'с НДС' if gross else 'без НДС'}."
        ),
    )


def kipa(row: dict) -> bool:
    return bool(
        row.get("supplier_inn") == "5047257410"
        and row.get("series") in KIPA
        and KIPA[row["series"]] == row.get("parser_profile")
    )


def rule(row: dict, prefix: str = "") -> str | None:
    terms = row.get(prefix + "source_terms") or {}
    if terms.get("adl"):
        return "adl"
    if gazovik.confirmed(row.get("source_details") or {}, terms):
        return "madas"
    if kipa(row) and terms.get("single_gross_price") is True:
        return "kipa"
    return None


def evaluate(row: dict, day: date, rate: dict | None, prefix: str = "") -> dict:
    """Одна проекция валовой цены. Тарифы АДЛ выбираются отдельно по партии."""
    kind = rule(row, prefix)
    if kind not in {"kipa", "madas"}:
        return row
    code = "USD" if kind == "kipa" else "EUR"
    terms = row[prefix + "source_terms"]
    amount = row.get(prefix + "listed_price")
    if (
        row.get(prefix + "currency") != code
        or not amount
        or amount <= 0
        or row.get(prefix + "price_status") != "numeric"
        or row.get(prefix + "vat_mode") != "included"
        or row.get(prefix + "price_with_vat") not in (None, amount)
        or any(
            row.get(prefix + k) is not None
            for k in ("price_without_vat", "retail_price", "wholesale_price")
        )
    ):
        return row
    result = convert(amount, code, rate, day)
    result["rule"] = kind
    result["unit"] = row.get(prefix + "price_unit")
    result["price_date"] = str(row.get("price_date") or "") or None
    details = result.get("formula") or result["error"]
    if kind == "kipa":
        result["source"] = row["series"]
        details += " Оценка для подбора и бюджета. Курс оплаты с поставщиком не согласован."
        if not result["price_date"]:
            details += " Дата прайса не указана."
    else:
        fields = row["source_details"]
        result["source"] = f"{fields['sheet']}!{fields['payment_cell']}"
        details = " ".join(
            filter(
                None,
                [details, terms.get("payment_note"), terms.get("supplier_note"), result["source"]],
            )
        )
        paid = row.get("payment_date")
        if isinstance(paid, date) and paid <= day:
            payment = convert(amount, code, row.get("payment_rate"), paid)
            result["payment"] = payment
            details += " На дату оплаты — " + (payment.get("formula") or payment["error"])
    row = {**row, prefix + "source_terms": dict(terms, valuation=result, assessment=details)}
    if "rub" in result:
        for field in ("listed_price", "price_with_vat"):
            row[prefix + field] = Decimal(result["rub"])
        row[prefix + "currency"] = "RUB"
    return row


def for_calculation(offer: dict, context: dict) -> dict:
    if context.get("comparison_currency") != "RUB" or (offer.get("source_terms") or {}).get(
        "valuation"
    ):
        return offer
    return evaluate(offer, context["date"], offer.get("cbr_rate"))
