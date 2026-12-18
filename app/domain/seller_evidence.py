# app/domain/seller_evidence.py
"""Проверка ссылок на доказательства. Ответ локальной модели сам по себе не является тарифом."""

import re
from decimal import Decimal, InvalidOperation

from app.domain.specification_quantities import unit

MONEY = re.compile(
    r"(?<![\d.,])(\d+(?:[ \u00a0]\d{3})*(?:[.,]\d{1,6})?)\s*(₽|руб\.?|RUB|р\.)(?!\w)", re.I
)
RATE = re.compile(
    r"\s*(?:/|за\s+)(?:(\d+)\s*)?(шт\.?|м|метр|кг|упак\.?|упаковку|бухту)(?!\w)", re.I
)
CONDITION = re.compile(
    r"доставк|итого|сумма|остаток|наличие\s*[:—-]|бонус|скидк|\bот\s*\d|кешбэк|рассрочк|заказ от|выгод|опт|акци|по карт|вместо|выкуп",
    re.I,
)


def verified_values(item: dict, blocks: dict) -> list[dict]:
    """Доказательства всегда локальны для конкретной страницы и отправленного блока."""
    output = []
    for f in item.get("facts") or []:
        if not isinstance(f, dict):
            continue
        field, value, ref, q = (f.get(k) for k in ("field", "value", "id", "quote"))
        if not all(isinstance(s, str) and s.strip() for s in (field, value, ref, q)):
            continue
        if ref not in blocks or q not in blocks[ref] or len(q) > 360 or len(value) > 240:
            continue
        if value not in q:
            continue
        if field in ("price", "minimum") and not re.fullmatch(
            r"\d[\d \u00a0]*(?:[.,]\d{1,8})?", value
        ):
            continue
        if field == "currency" and not re.fullmatch(r"₽|руб\.?|RUB|р\.", value, re.I):
            continue
        if field == "unit" and not re.fullmatch(
            r"шт\.?|м|метр|кг|упак\.?|упаковку|бухту", value, re.I
        ):
            continue
        if field in ("minimum", "price", "unit") and not re.search(
            r"(?<![\w.,])" + re.escape(value) + r"(?!\w|[.,]\d)", q, re.I
        ):
            continue
        output.append(
            dict(
                field=field, value=value, id=ref, quote=q, method="shared-vlm", precision="literal"
            )
        )
    return output


def _amount(raw):
    try:
        n = Decimal(str(raw).replace("\u00a0", "").replace(" ", "").replace(",", "."))
        if n.is_finite() and 0 < n < 10**13:
            return n
    except InvalidOperation:
        pass
    return None


def _rates(item, blocks):
    """Тариф требует явной связи суммы, валюты и единицы в одном фрагменте."""
    refs = {}
    for f in item["facts"]:
        refs.setdefault(f["id"], {}).setdefault(f["field"], set()).add(f["value"])
    for ref, fields in refs.items():
        if not ref.startswith(("body", "price")):
            continue
        text = blocks[ref]
        if CONDITION.search(text):
            continue
        amounts = list(MONEY.finditer(text))
        if len(amounts) != 1:
            continue
        m = amounts[0]
        if m[1] not in fields.get("price", ()) or m[2] not in fields.get("currency", ()):
            continue
        basis = RATE.match(text, m.end())
        if not basis or basis[2] not in fields.get("unit", ()):
            continue
        if (amount := _amount(m[1])) and (count := _amount(basis[1] or "1")):
            yield amount, unit(basis[2]), count, ref


def _surcharges(items, blocks):
    """Условие оплаты не меняет базовую цену и не даёт ставку для общего пересчёта."""
    for item in items:
        for fact in item["facts"]:
            if fact["field"] not in {"vat", "conditions"}:
                continue
            text = blocks[fact["id"]]
            match = re.search(
                r"(?:прибавляется|добавляется|дополнительно|плюс|\+)\s*\+?\s*(\d{1,2})\s*%\s*НДС\b",
                text,
                re.I,
            )
            if match and match[1] in fact["quote"]:
                basis = " при безналичном расчёте" if re.search(r"безналичн", text, re.I) else ""
                yield f"По условиям продавца{basis} добавляется {match[1]}% НДС. Сумма указана до доплаты."


def _standalone(card, items, ref, amount):
    """Цена без микроразметки требует той же карточки, полного названия и явной базы."""
    blocks = card["blocks"]
    if not any(
        any(
            f["id"] == "name" and f["field"] == "name" and f["value"] == card["name"]
            for f in item["facts"]
        )
        and any(f["field"] == "price" and f["id"] == ref for f in item["facts"])
        for item in items
    ):
        return False
    if not re.fullmatch(
        r"цена\s*[:—-]?\s*" + MONEY.pattern + RATE.pattern + r"\s*\.?",
        blocks[ref],
        re.I,
    ):
        return False
    # Не достраиваем тариф при других суммах, упаковках или условиях продажи.
    for text in blocks.values():
        if re.search(
            r"наличи[яе]\s*нет|нет в наличии|под заказ|кратност|упаков|минимальн|оптом|по карт|только для|без НДС|скидк|акци[яи]|доставк|итого|от\s+\d",
            text,
            re.I,
        ):
            return False
        if any(_amount(m[1]) != amount for m in MONEY.finditer(text)):
            return False
    return True


def enrich_card(card: dict, items: list[dict]) -> dict:
    """Заполняем только пропуски одной модификации, сохраняя исходные условия и запреты."""
    if card.get("conflicts") or card.get("listing") or card.get("rows") or not card.get("name"):
        return card
    blocks = card.get("blocks", {})
    options = card.get("tariffs", [])
    if len(options) > 1:
        return card
    rates = {}
    changes = {}
    for item in items:
        for amount, u, count, ref in _rates(item, blocks):
            rates[(amount, u, count)] = ref
        for f in item["facts"]:
            field = f["field"]
            if field not in ("mpn", "seller"):
                continue
            label = r"(?:артикул производителя|mpn)" if field == "mpn" else "продавец"
            if re.fullmatch(label + r"\s*[:—-]?\s*" + re.escape(f["value"]), blocks[f["id"]], re.I):
                changes.setdefault(field, set()).add(f["value"])
    original = options[0] if options else {}
    result = dict(card)
    if conditions := list(dict.fromkeys(_surcharges(items, blocks))):
        result["surcharges"] = conditions
    for field, values in changes.items():
        if len(values) == 1 and (
            not card.get(field) or field == "seller" and card[field] == card.get("domain")
        ):
            result[field] = next(iter(values))
    if not rates:
        return result
    conflicts = list(card.get("conflicts", []))
    for amount, u, count in rates:
        if (
            original.get("amount")
            and _amount(original["amount"]) != amount
            or original.get("unit")
            and unit(original["unit"]) != u
            or original.get("currency")
            and original["currency"] != "RUB"
            or original.get("basis")
            and _amount(original["basis"]) != count
        ):
            conflicts.append("Тариф страницы расходится с подтверждённым фрагментом")
    if len(rates) > 1:
        conflicts.append("Несколько подтверждённых тарифов без привязки к исполнению")
    if conflicts:
        return dict(result, conflicts=list(dict.fromkeys(conflicts)))
    (amount, u, count), ref = next(iter(rates.items()))
    if original.get("amount") and original.get("unit") and original.get("currency"):
        return result
    # Для нового тарифа исключаем неоднозначность и неподтверждённые условия продажи.
    if not options:
        if not _standalone(card, items, ref, amount):
            return result
        original = dict(quote=blocks[ref], availability=None, vat_mode="unknown", delivery=None)
    elif not original.get("amount"):
        return result
    if any(
        re.search(
            r"минимальн\w* (заказ|партия)|кратност|кратно\s+\d|заказ от|только упаковк", s, re.I
        )
        for s in blocks.values()
    ) and not (original.get("minimum") or original.get("increment")):
        return result
    tariff = dict(
        original,
        amount=str(amount),
        unit=u,
        basis=str(count),
        currency="RUB",
        proof=ref,
        method="shared-vlm+parser",
    )
    return dict(result, tariffs=[tariff])
