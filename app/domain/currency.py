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
    vat_mode: str | None = None,
    original_currency: str | None = None,
) -> dict:
    """Снимок содержит рубли за единицу. Номинал учтён один раз при чтении ЦБ."""
    data = snapshot or {}
    fields = (data.get("rates") or {}).get(code)
    if fields is None and code == "EUR" and "rates" not in data:
        fields = dict(unit=data.get("eur"), effective=data.get("effective"), url=data.get("url"))
    mode = vat_mode or ("included" if gross else "excluded")
    tax = {"included": "с НДС", "excluded": "без НДС", "no_vat": "без НДС"}.get(
        mode, "НДС не указан"
    )
    original = format(amount, "f")
    if amount.is_finite() and len(original.partition(".")[2].rstrip("0")) <= 2:
        original = f"{amount:.2f}"
    result = dict(
        original=original,
        currency=code,
        coefficient=str(coefficient),
        day=day.isoformat(),
        vat_mode=mode,
    )
    if original_currency:
        result["original_currency"] = original_currency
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
            error=f"Валюта {original_currency or code} указана в прайсе. Нет подтверждённого курса {code} ЦБ РФ "
            f"на {day:%d.%m.%Y}. Оценка в рублях недоступна.",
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
            f"Оценка на {day:%d.%m.%Y} · {original} {original_currency or code} × {unit} ₽/{code} "
            f"× {coefficient} (ЦБ с {effective:%d.%m.%Y}) = {rub:.2f} ₽ "
            f"{tax}."
        ),
    )


def kipa(row: dict) -> bool:
    return bool(
        row.get("supplier_inn") == "5047257410"
        and row.get("series") in KIPA
        and KIPA[row["series"]] == row.get("parser_profile")
    )


# Порядок соответствует основному тарифу в карточке. Выбор для закупки выполняется отдельно.
FIELDS = ("wholesale_price", "price_with_vat", "price_without_vat", "listed_price", "retail_price")


def rule(row: dict, prefix: str = "") -> str | None:
    terms = row.get(prefix + "source_terms") or {}
    if terms.get("adl"):
        return "adl"
    if terms.get("valuations") or terms.get("valuation"):
        return None
    if terms.get("currency_assumption"):
        return "unspecified"
    if terms.get("ridan"):
        # Условные единицы привязаны к евро только для подтверждённой области действия.
        code = row.get(prefix + "currency")
        if code == "RUB":
            return None
        if code == "EUR" and (
            terms.get("original_currency") == "EUR"
            or (
                terms.get("original_currency") == "у.е."
                and terms.get("rate_condition")
                and _positive(terms.get("rate_factor"))
            )
        ):
            return "ridan"
        return "unspecified"
    if gazovik.confirmed(row.get("source_details") or {}, terms):
        return "madas"
    if kipa(row) and terms.get("single_gross_price") is True:
        return "kipa"
    if terms.get("payment_note") and row.get("parser_profile") == "efi_special":
        return "payment"
    if gazovik.payment(terms.get("payment_note")):
        # Для особого условия MADAS нужна привязка к листу и ячейке.
        return None
    if terms.get("conflicting_prices") or any(
        c != "RUB" for c in (terms.get("currency_by_field") or {}).values()
    ):
        return "cbr"
    if row.get(prefix + "currency") not in (None, "", "RUB") or (
        not row.get(prefix + "currency") and terms.get("source_currency")
    ):
        return "cbr"
    return None


def _vat(row: dict, prefix: str, terms: dict, key: str) -> str:
    tax = (terms.get("vat_by_field") or {}).get(key) or (row.get("vat_by_field") or {}).get(key)
    if isinstance(tax, dict):
        tax = tax.get("vat_mode")
    if tax:
        return tax
    mode = row.get(prefix + "vat_mode") or "unknown"
    if key in {"price_with_vat", "price_without_vat"} and mode != "no_vat":
        return "included" if key == "price_with_vat" else "excluded"
    if (
        key in ("retail_price", "wholesale_price")
        and row.get("purchase_price_field") != key
        and any(row.get(prefix + other) is not None for other in FIELDS if other != key)
    ):
        return "unknown"
    return mode


def _value(
    row: dict,
    prefix: str,
    terms: dict,
    key: str,
    amount: Decimal,
    code: str,
    day: date,
    rate: dict | None,
    kind: str,
) -> dict:
    mode = _vat(row, prefix, terms, key)
    original = terms.get("original_currency") if kind == "ridan" else None
    factor = Decimal(str(terms["rate_factor"])) if original == "у.е." else Decimal("1.00")
    if kind == "ridan":
        # Убираем только дописанные разрядностью БД нули. Расчёт ведём до копейки результата.
        amount = amount.normalize()
    result = convert(amount, code, rate, day, factor, vat_mode=mode, original_currency=original)
    result.update(
        rule=kind,
        field=key,
        unit=row.get(prefix + "price_unit"),
        price_date=str(row.get("price_date") or terms.get("price_date") or "") or None,
        source=row.get("series"),
    )
    details = result.get("formula") or result["error"]
    if kind == "ridan":
        result["price_date"] = terms.get("price_date")
        result["source"] = terms.get("filename")
        if terms.get("rate_condition"):
            details += " " + terms["rate_condition"].rstrip(". ") + "."
        details += " Розничная оценка для бюджета. Сумму к оплате уточните у Ридан."
    elif kind in {"madas", "payment"}:
        if kind == "madas":
            fields = row["source_details"]
            result["source"] = f"{fields['sheet']}!{fields['payment_cell']}"
        details = " ".join(
            filter(
                None,
                [
                    details,
                    terms.get("payment_note"),
                    terms.get("supplier_note"),
                    result["source"] if kind == "madas" else None,
                ],
            )
        )
        paid = row.get("payment_date")
        if isinstance(paid, date) and paid <= day:
            payment = convert(amount, code, row.get("payment_rate"), paid, vat_mode=mode)
            result["payment"] = payment
            details += " На дату оплаты — " + (payment.get("formula") or payment["error"])
    elif terms.get("unconfirmed_client_prices"):
        details += " Цена для клиента. Закупочная цена не подтверждена."
    else:
        details += " Оценка для подбора и бюджета. Курс оплаты с поставщиком не согласован."
    if not result["price_date"]:
        details += " Дата прайса не указана."
    result["assessment"] = details
    return result


def _positive(value) -> Decimal | None:
    try:
        n = Decimal(str(value))
        return n if n.is_finite() and n > 0 else None
    except InvalidOperation:
        return None


def evaluate(row: dict, day: date, rate: dict | None, prefix: str = "") -> dict:
    """Создаёт проекцию для показа. Сумма и валюта изменяются только вместе для конкретного поля."""
    kind = rule(row, prefix)
    if kind in (None, "adl"):
        return row
    terms = dict(row.get(prefix + "source_terms") or {})
    key_currency = prefix + "currency"
    code = row.get(key_currency)
    if kind == "unspecified":
        return {**row, key_currency: None}
    if kind in ("kipa", "madas") and not terms.get("currency_by_field"):
        amount = row.get(prefix + "listed_price")
        if (
            code != ("USD" if kind == "kipa" else "EUR")
            or not _positive(amount)
            or row.get(prefix + "vat_mode") != "included"
            or row.get(prefix + "price_with_vat") not in (None, amount)
        ):
            return row
    if not code and terms.get("source_currency"):
        code = terms["source_currency"]
    projected = {**row, prefix + "source_terms": terms}
    if terms.get("conflicting_prices"):
        terms["conflict_valuations"] = [
            _value(row, prefix, terms, k, n, iso, day, rate, "cbr")
            for variant in terms["conflicting_prices"]
            for k, v, iso in variant
            if iso and iso != "RUB" and (n := _positive(v))
        ]
    if row.get(prefix + "price_status", "numeric") != "numeric":
        return projected
    by_field = terms.get("currency_by_field") or {}
    other = dict(terms.get("additional_prices") or {})
    values = {}
    currencies = {}
    for key in (*FIELDS, *other):
        raw = other[key] if key in other else row.get(prefix + key)
        if raw is None:
            continue
        if not (value := _positive(raw)):
            if key in other:
                other.pop(key)
            else:
                projected[prefix + key] = None
            continue
        iso = by_field.get(key, None if terms.get("unconfirmed_client_prices") else code)
        if isinstance(iso, str):
            iso = iso.strip().upper() or None
        if iso == "RUR":
            iso = "RUB"
        currencies[key] = iso
        if not iso or iso == "RUB":
            continue
        if (
            not isinstance(iso, str)
            or len(iso) != 3
            or not iso.isascii()
            or not iso.isalpha()
            or iso in {"XXX", "XTS"}
        ):
            currencies[key] = None
            continue
        data = _value(row, prefix, terms, key, value, iso, day, rate, kind)
        values[key] = data
        if "rub" not in data:
            continue
        currencies[key] = "RUB"
        if key in other:
            other[key] = data["rub"]
        else:
            projected[prefix + key] = Decimal(data["rub"])
    if "additional_prices" in terms:
        terms["additional_prices"] = other
    if not currencies:
        return projected
    if by_field or values:
        terms["currency_by_field"] = currencies
    first = next((k for k in FIELDS if currencies.get(k) == "RUB"), next(iter(currencies)))
    projected[key_currency] = currencies[first]
    if values:
        terms["valuations"] = values
        if first in values:
            terms.update(valuation=values[first], assessment=values[first]["assessment"])
    return projected


def for_calculation(offer: dict, context: dict) -> dict:
    """Исключает только недоступные тарифы. Их оригиналы остаются в представлении карточки."""
    target = context.get("comparison_currency")
    if target == "RUB" and (
        "cbr_rate" in offer or "currency_snapshot" in context or "price_status" in offer
    ):
        offer = evaluate(
            offer, context["date"], offer.get("cbr_rate") or context.get("currency_snapshot")
        )
    terms = offer.get("source_terms") or {}
    if terms.get("currency_assumption"):
        return dict(offer, currency=None)
    currencies = terms.get("currency_by_field") or {}
    if not currencies or offer.get("currency") != target and target not in currencies.values():
        return offer
    return {
        **offer,
        "currency": target,
        **{k: None for k in FIELDS if currencies.get(k, offer.get("currency")) != target},
    }


def selected(terms: dict, field: str) -> dict | None:
    """Снимок именно оплачиваемого тарифа. У старых расчётов было одно поле."""
    if field == "contract_price":
        return None
    if "valuations" not in terms:
        return terms.get("valuation")
    return terms["valuations"].get("listed_price" if field == "purchase_price" else field)
