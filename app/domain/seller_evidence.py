# app/domain/seller_evidence.py
"""Проверка ссылок на доказательства. Ответ локальной модели сам по себе не является тарифом."""

import re
from decimal import Decimal, InvalidOperation

from app.domain.catalog import fingerprint
from app.domain.specification_quantities import number, unit

ANALYSIS_VERSION = 3
AMBIGUOUS = "Значения цены расходятся"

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


def tariff_notes(card: dict) -> list[str]:
    """Пояснения для деталей предложения, комментария Excel и кандидатов 1С."""
    decision = card.get("tariff_decision") or {}
    notes = []
    if decision.get("reason") and decision.get("status") != "resolved":
        notes.append(decision["reason"])
    options = card.get("tariff_options") or card.get("tariffs", [])
    for t in options:
        if not t.get("amount") or (len(options) == 1 and not t.get("restriction")):
            continue
        basis = t.get("basis")
        u = t.get("unit") or "единица не подтверждена"
        if basis and basis != "1":
            u = f"{basis} {u}"
        details = [
            t.get("label") or "Тариф",
            f"{t['amount']} {t.get('currency') or '?'} / {u}",
            t.get("variant"),
            t.get("seller"),
            t.get("region"),
            t.get("quote", "")[:240],
            t.get("restriction"),
        ]
        notes.append(" · ".join(dict.fromkeys(x for x in details if x)))
    return list(dict.fromkeys(notes))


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


def payment_terms(blocks: dict) -> dict:
    """Доплата при безналичном расчёте не задаёт налоговую ставку для всех покупателей."""
    warnings = []
    rates = set()
    for text in blocks.values():
        match = re.search(
            r"(?:прибавляется|добавляется|дополнительно|доплата|плюс|\+)\s*\+?\s*(\d{1,2})\s*%\s*(НДС\b)?",
            text,
            re.I,
        )
        cashless = re.search(r"безналичн|по безналу", text, re.I)
        if match and (cashless or match[2]):
            basis = " при безналичном расчёте" if cashless else ""
            tax = " НДС" if match[2] else ""
            warnings.append(f"По условиям продавца{basis} добавляется {match[1]}%{tax}.")
            if cashless:
                rates.add(match[1])
        elif cashless and re.search(r"доплат|наценк|уточн", text, re.I):
            warnings.append("Условия доплаты при безналичном расчёте не подтверждены")
    if not warnings:
        return {}
    return dict(
        surcharges=list(dict.fromkeys(warnings)),
        cashless_rate=next(iter(rates)) if len(rates) == 1 else None,
    )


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
    result.update(payment_terms(blocks))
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


def _decision(status: str, tariffs: list, reason: str, selected=None) -> dict:
    return dict(
        status=status,
        tariff_id=selected["id"] if selected else None,
        evidence_ids=selected["evidence_ids"] if selected else [],
        alternatives=[t["id"] for t in tariffs if t is not selected],
        reason=reason,
    )


def bind_tariffs(card: dict) -> dict:
    """Известная подпись специального тарифа отделяет его от общедоступной цены."""
    options = card["tariffs"]
    if len(options) < 2:
        return card
    card["tariff_options"] = options
    card["tariff_proof"] = {
        t["id"]: fingerprint([t, [card["blocks"][k] for k in t["evidence_ids"]]]) for t in options
    }
    active = [t for t in options if not t.get("restriction")]
    active_unit = card["blocks"].get("active_unit")
    if active_unit and all(t.get("unit") for t in options):
        active = [t for t in active if t["unit"] == active_unit]
    if (
        len(active) == 1
        and not card["conflicts"]
        and all(
            t is active[0]
            or t.get("special")
            or (active_unit and t.get("unit") and t["unit"] != active_unit)
            for t in options
        )
    ):
        card["tariffs"] = active
        card["tariff_decision"] = _decision(
            "resolved", options, "Действующая цена без специальных условий", active[0]
        )
    else:
        card["conflicts"].append(AMBIGUOUS)
        card["tariff_decision"] = _decision(
            "ambiguous", options, "Несколько тарифов, требуется уточнение условий"
        )
    return card


def _distinct_target(tariff: dict, row: dict, card: dict) -> bool:
    """Вывод модели принимаем только при независимо проверяемой связи с исполнением."""
    if (
        tariff.get("restriction")
        or not number(tariff.get("amount"))
        or not number(tariff.get("basis"))
    ):
        return False
    if tariff.get("currency") != "RUB" or not tariff.get("unit"):
        return False
    if unit(tariff["unit"]) != unit(row.get("unit")):
        return False
    if card.get("sku") and tariff.get("sku") != card["sku"]:
        return False
    target = row["name"].casefold()

    def contains(label):
        return re.search(r"(?<!\w)" + re.escape(label.casefold()) + r"(?!\w)", target)

    if (
        tariff.get("variant")
        and tariff["variant"] != card.get("variant")
        and not contains(tariff["variant"])
    ):
        return False
    for option in card["tariff_options"]:
        if option is tariff or option.get("special"):
            continue
        if option.get("region") and tariff.get("region"):
            regions = (row.get("search_region") or "").casefold().split(" и ")
            if (
                tariff["region"].casefold() in regions
                and option["region"].casefold() not in regions
            ):
                continue
        if option.get("variant") and tariff.get("variant"):
            if contains(tariff["variant"]) and not contains(option["variant"]):
                continue
        if option.get("unit") and option["unit"] != tariff["unit"] and not option.get("pack"):
            continue
        if number(option.get("tier")) and number(option["tier"]) > (
            number(row.get("quantity")) or 0
        ):
            continue
        return False
    return True


def resolve_tariff(row: dict, card: dict, blocks: dict, choice: dict | None) -> dict:
    """Модель только указывает на уже извлечённый тариф. Новых сумм и условий не принимает."""
    options = card["tariff_options"]

    def fallback(reason):
        return dict(card, tariff_decision=dict(card["tariff_decision"], reason=reason))

    if not choice:
        return fallback("Нет ответа локальной модели, тариф не определён")
    by_id = {t["id"]: t for t in options}
    ids, alternatives = choice.get("evidence_ids"), choice.get("alternatives")
    if (
        set(choice) != set(card["tariff_decision"])
        or not isinstance(choice.get("reason"), str)
        or not all(
            isinstance(a, list) and all(isinstance(k, str) and k in allowed for k in a)
            for a, allowed in ((ids, blocks), (alternatives, by_id))
        )
    ):
        return fallback("Локальная модель указала неподтверждённые фрагменты или тарифы")
    if choice["status"] in ("ambiguous", "unknown") and choice["tariff_id"] is None:
        return dict(
            card,
            tariff_decision=dict(choice, reason=choice["reason"][:280] or "Тариф не установлен"),
        )
    key = choice["tariff_id"]
    if (
        choice["status"] != "resolved"
        or not isinstance(key, str)
        or key not in by_id
        or key in alternatives
    ):
        return fallback("Не подтверждён ID тарифа")
    t = by_id[key]
    required = t["evidence_ids"]
    if (
        not required
        or set(required) != set(ids)
        or any(card["blocks"].get(k) != blocks[k] for k in required)
        or fingerprint([t, [blocks[k] for k in required]]) != card["tariff_proof"].get(key)
        or card["conflicts"] != [AMBIGUOUS]
        or not _distinct_target(t, row, card)
    ):
        return fallback("Привязка тарифа к исполнению и условиям не подтверждена")
    return dict(
        card,
        tariffs=[t],
        conflicts=[],
        variant=t.get("variant") or card.get("variant"),
        sku=t.get("sku") or card.get("sku"),
        tariff_decision=dict(choice, reason=choice["reason"][:280]),
    )
