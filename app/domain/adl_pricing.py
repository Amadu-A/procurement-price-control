# app/domain/adl_pricing.py
"""Выбор действующей розницы АДЛ на дату оценки и на весь объём партии."""

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from app.domain.currency import convert, today
from app.domain.specification_quantities import display, number, unit

_FORMULA = re.compile(r"(?:1\s*)?у\.?\s*е\.?\s*=\s*курс\s*евро\s*цб\s*\+\s*5\s*%", re.I)


def _date(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _rubles(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _basis(
    row: dict | None, rate: dict, day: date, evidence: dict
) -> tuple[Decimal | None, str, str]:
    if not row:
        return None, "missing", "Нет обычного предложения АДЛ"
    stamp = _date(row.get("stamp"))
    if not stamp or stamp > day:
        return None, "invalid", "Не подтверждена дата базового прайса АДЛ"
    if row.get("status") in {"request", "on_request"}:
        return None, "on_request", "Цена АДЛ по запросу"
    if row.get("status") in {"empty", "missing"}:
        return None, "missing", "В базовом прайсе АДЛ цена отсутствует"
    net = number(row.get("net"))
    if not net or row.get("status") not in {"priced", "numeric"}:
        return None, "invalid", "Базовая цена АДЛ требует проверки"
    if row.get("currency") == "RUB":
        return _rubles(net), "numeric", "Базовая цена АДЛ, без НДС"
    if row.get("currency") != "ADL_UE":
        return None, "invalid", "Не подтверждена валюта АДЛ"
    original = f"{display(net)} у. е."
    if not _FORMULA.fullmatch((row.get("formula") or "").strip()):
        return None, "invalid", f"{original} · Не подтверждена формула АДЛ"
    quote = convert(net, "EUR", rate, day, Decimal("1.05"), gross=False)
    if quote.get("error") or not quote.get("url"):
        return (
            None,
            "invalid",
            f"{original} · Нет подтверждённого курса EUR ЦБ РФ на {day:%d.%m.%Y}",
        )
    evidence.update(
        quote,
        rule="adl",
        currency="ADL_UE",
        rate_currency="EUR",
        unit=row.get("unit"),
        price_date=str(row.get("stamp") or "")[:10],
    )
    effective = _date(quote["effective"])
    eur = Decimal(quote["rate"])
    total = Decimal(quote["rub"])
    return (
        total,
        "numeric",
        (
            f"АДЛ · {original} × {display(eur)} ₽/EUR × 1,05 = {total} ₽ без НДС. "
            f"Курс ЦБ РФ от {effective:%d.%m.%Y}, оценка на {day:%d.%m.%Y}"
        ),
    )


def _exclusion(row: dict, base: dict | None, requested: Decimal | None, day: date) -> str:
    if row.get("suspended"):
        return "Публикация акции АДЛ требует проверки."
    if row.get("valid_until"):
        expiry = _date(row["valid_until"])
        if not expiry or expiry < day:
            return "Срок действия акции АДЛ истёк или не подтверждён."
    if (
        row.get("currency") != "RUB"
        or not number(row.get("net"))
        or row.get("status") not in ("candidate", "numeric")
    ):
        return "Не подтверждена цена акции АДЛ."
    measure = unit(row.get("unit"))
    if not measure or (base and measure != unit(base.get("unit"))):
        return "Не подтверждена единица акции АДЛ."
    if row.get("quantity") is not None:
        limit = number(row["quantity"])
        if not limit or not requested:
            return "Не подтверждено количество для акции АДЛ."
        if requested > limit:
            return (
                f"Акция АДЛ ограничена {display(limit)} {measure} "
                f"на запрошенные {display(requested)} {measure} Возможна только частичная поставка по акции."
            )
    return ""


def _active(
    promos: list[dict], base: dict | None, quantity: Decimal | None, day: date
) -> tuple[list[dict], list[str]]:
    """Учитываем только последнее издание каждой кампании, даже если его лимит исчерпан."""
    latest = {}
    available = []
    warnings = []
    for row in promos:
        stamp = _date(row.get("stamp"))
        if not stamp or stamp > day:
            warnings.append("Дата спецпредложения АДЛ не подтверждена на день расчёта.")
            continue
        series = row["series"]
        latest[series] = max(stamp, latest.get(series, stamp))
        available.append((stamp, row))
    accepted = []
    for stamp, row in available:
        if stamp != latest[row["series"]]:
            continue
        reason = _exclusion(row, base, quantity, day)
        if reason:
            warnings.append(reason)
        else:
            accepted.append((stamp, row))
    if not accepted:
        return [], warnings
    newest = max(stamp for stamp, _ in accepted)
    return [r for s, r in accepted if s == newest], warnings


def evaluate(terms: dict, quantity: Decimal | None = Decimal(1), day: date | None = None) -> dict:
    """Суммы остаются Decimal. Дата публикации и курс всегда имеют разное происхождение."""
    day = day or today()
    base = terms.get("base")
    evidence = {}
    amount, status, reason = _basis(base, terms.get("rate") or {}, day, evidence)
    chosen = base
    offers, warnings = _active(terms.get("promos") or [], base, number(quantity), day)
    if offers:
        # Стоимость никогда не используется в качестве сортировочного ключа.
        offer = min(offers, key=lambda r: (r["series"], str(r.get("line_id", ""))))
        prices = {_rubles(number(r["net"])) for r in offers}
        if len(prices) > 1:
            warnings.append("Конфликт цен акций АДЛ одной даты. Нужна проверка.")
            if not base:
                status = "invalid"
        elif amount is not None and amount < next(iter(prices)):
            warnings.append("Базовая цена ниже акционной. Условия акции АДЛ требуют проверки.")
        else:
            chosen = offer
            amount, status = next(iter(prices)), "numeric"
            reason = "Специальное предложение АДЛ, без НДС"
            if offer.get("page"):
                reason += f" · стр. {offer['page']}"
            if offer.get("code"):
                reason += f" · код {offer['code']}"
            if limit := number(offer.get("quantity")):
                reason += f" · до {display(limit)} {unit(offer['unit'])}"
            else:
                warnings.append("Остаток по акции АДЛ неизвестен. Уточните наличие.")
    if chosen is base and base and amount:
        if warnings:
            warnings.append("Базовая цена применена ко всему объёму.")
        if base.get("price_cell"):
            reason += f" · {base.get('sheet', '')} {base['price_cell']}"
    return dict(
        amount=amount,
        status=status,
        stamp=(chosen or {}).get("stamp") or "",
        chosen=chosen,
        valuation=evidence if chosen is base and evidence else None,
        reason=reason,
        warning=" ".join(dict.fromkeys(warnings)),
    )
