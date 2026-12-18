# app/application/kimi_cards.py
"""Проверка ссылок конкретного ответа Kimi и расчёт партии по карточкам продавцов."""

import re
from urllib.parse import unquote, urlsplit
from uuid import UUID, uuid5

from app.application.source_ports import SourceAccessError
from app.domain.catalog import fingerprint
from app.domain.seller_evidence import tariff_notes
from app.domain.specification_article_codes import (
    article,
    extended_code,
    other_execution,
    requested_codes,
)
from app.domain.specification_online import WEB_OFFERS_LIMIT, document_link, now, visible_web_offer
from app.domain.specification_profiles import norm
from app.domain.specification_quantities import PriceUnavailable, number, unit
from app.domain.specification_review import EMPTY
from app.domain.specification_seller import can_replace, check_product, indicative_batch, quote


def _target(url: str) -> tuple:
    parts = urlsplit(url)
    return parts.hostname.removeprefix("www."), unquote(parts.path).rstrip("/"), parts.query


def _product(hit: dict, card: dict, row: dict) -> dict:
    domain, path, query = _target(hit["url"])
    if (domain, path, query) != _target(card["url"]):
        raise PriceUnavailable("Перенаправление на другую страницу или исполнение")
    if not (path or query) or re.search(r"/(search|poisk|blog|news|articles)(?:/|$)", path, re.I):
        raise PriceUnavailable("Ссылка не ведёт на конкретный товар")
    if card.get("rows"):
        rows = [r for r in card["rows"] if norm(r["name"]) == norm(row["name"])]
        if not rows and hit.get("product_name"):
            rows = [r for r in card["rows"] if norm(r["name"]) == norm(hit["product_name"])]
        if rows:
            options = [r["tariff"] for r in rows]
            return dict(
                url=hit["url"],
                name=rows[0]["name"],
                tariffs=options,
                conflicts=["Значения цены расходятся"] if len(rows) > 1 else [],
                seller=card["seller"],
                domain=domain,
                region=card.get("region"),
                checked_at=card["checked_at"],
            )
        raise PriceUnavailable("Не найдена однозначная строка таблицы")
    # Противоречащие тарифы одной карточки показываем для сверки, не выбирая цену.
    if any(
        not c.startswith(("Значения цены", "Единицы цены", "Количество в базе цены"))
        for c in card.get("conflicts", [])
    ):
        raise PriceUnavailable(" · ".join(card["conflicts"][:2]))
    if not card.get("name") or card.get("listing"):
        raise PriceUnavailable("Не удалось определить конкретное исполнение")
    if (
        hit.get("article")
        and card.get("mpn")
        and norm(hit["article"]) not in {norm(card["mpn"]), norm(card.get("sku"))}
    ):
        raise PriceUnavailable("Артикул предложения отличается от карточки")
    if hit.get("brand") and card.get("brand") and norm(hit["brand"]) != norm(card["brand"]):
        raise PriceUnavailable("Бренд предложения отличается от карточки")
    return dict(card, url=hit["url"])


def _tariff(hit: dict, card: dict, fresh: bool) -> dict:
    """Само совпадение цены не разрешает выбирать между несколькими тарифами."""
    if card.get("conflicts"):
        raise PriceUnavailable(" · ".join(card["conflicts"][:2]))
    decision = card.get("tariff_decision") or {}
    if decision.get("status") in {"ambiguous", "unknown"}:
        raise PriceUnavailable(decision.get("reason") or "Тариф не подтверждён")
    options = card.get("tariffs", [])
    if not options:
        raise PriceUnavailable("Нет подтверждённого тарифа на странице")
    if len(options) > 1:
        options = [
            t
            for t in options
            if unit(t.get("unit")) == unit(hit.get("unit"))
            and (not t.get("seller") or norm(t["seller"]) == norm(hit.get("supplier")))
        ]
    if len(options) != 1:
        raise PriceUnavailable("Тариф или продавец не определены однозначно")
    t = options[0]
    if t.get("restriction"):
        raise PriceUnavailable(t["restriction"])
    if not number(t.get("amount")):
        raise PriceUnavailable("Цена на странице отсутствует")
    if not fresh and number(hit.get("price")) and number(t["amount"]) != number(hit["price"]):
        raise PriceUnavailable(
            f"Цены расходятся. В выдаче {hit['price']} {hit.get('currency') or ''}, на странице {t['amount']} {t.get('currency') or ''} / {t.get('unit') or '?'}"
        )
    if not t.get("unit"):
        raise PriceUnavailable("На странице продавца не подтверждена единица цены")
    if hit.get("unit") and unit(hit["unit"]) != unit(t.get("unit")):
        raise PriceUnavailable("Единица из выдачи не совпала с карточкой")
    if (
        hit.get("search_basis")
        and hit.get("unit")
        and number(hit["search_basis"]) != number(t.get("basis", "1"))
    ):
        raise PriceUnavailable("Количество в базе цены отличается от выдачи")
    currency = (hit.get("currency") or "").upper()
    if currency in {"РУБ", "РУБ.", "₽", "RUR"}:
        currency = "RUB"
    if currency and currency != t.get("currency"):
        raise PriceUnavailable("Валюта цены не подтверждена")
    vat = norm(hit.get("vat"))
    if (re.search(r"без ндс|excluded", vat) and t.get("vat_mode") == "included") or (
        re.search(r"с ндс|included", vat) and t.get("vat_mode") == "excluded"
    ):
        raise PriceUnavailable("Расходятся условия по НДС")
    if re.search(
        r"нет в наличии|под заказ|out.of.stock|unavailable", norm(hit.get("availability"))
    ):
        raise PriceUnavailable("В выдаче не подтверждено наличие")
    kind = hit.get("price_kind") or ""
    evidence = hit.get("evidence") or ""
    if (
        re.search(
            r"\b(?:от|from|range|starting|по запросу|условная|акционная|скидка|диапазон)\b",
            kind,
            re.I,
        )
        or kind == "Условная цена, цена от или по запросу"
        or re.search(r"(?:\bот\s*|\d\s*(?:[—–-]|до)\s*)\d[\d\s,.]*\s*(?:₽|руб|RUB)", evidence, re.I)
        or (re.search(r"опт|wholesale", kind, re.I) and not t.get("tier"))
    ):
        raise PriceUnavailable("Цена из выдачи зависит от дополнительных условий")
    pack = t.get("pack") or {}
    if (
        hit.get("pack_quantity") and number(hit["pack_quantity"]) != number(pack.get("quantity"))
    ) or (hit.get("pack_unit") and unit(hit["pack_unit"]) != unit(pack.get("unit"))):
        raise PriceUnavailable("Размер упаковки не подтверждён")
    if hit.get("min_quantity") and number(hit["min_quantity"]) != number(
        t.get("minimum") or t.get("tier") or "1"
    ):
        raise PriceUnavailable("Минимальная партия не подтверждена")
    return t


def _raw_unit(name, basis):
    return f"{basis} {name}" if name and number(basis) not in (None, 1) else name


def _advice(
    job: dict, row: dict, hit: dict, region: str, checked: str, reason: str, check: dict
) -> dict:
    """Наблюдение с URL и исходным тарифом не участвует в бюджете и заказе."""
    domain = _target(hit["url"])[0]
    key = str(
        uuid5(
            UUID(str(job["id"])),
            fingerprint(
                [
                    row["row_id"],
                    region,
                    hit["url"],
                    hit.get("product_name") or "Карточка продавца",
                    hit.get("article"),
                    hit.get("unit"),
                    hit.get("supplier"),
                ]
            ),
        )
    )
    version = str(uuid5(UUID(key), fingerprint([checked, hit, reason])))
    return EMPTY | dict(
        offer_id=key,
        offer_version_id=version,
        web_version=version,
        source_url=hit["url"],
        web_offer_url=hit["url"],
        source_type="web",
        supplier_name=hit.get("supplier") or None,
        seller_domain=domain,
        source_description=hit.get("supplier") or domain,
        search_region=region,
        region=hit.get("region"),
        product_name=hit.get("product_name") or "Карточка продавца",
        product_article=hit.get("article"),
        raw_price=hit.get("price"),
        raw_unit=_raw_unit(hit.get("unit"), hit.get("search_basis")),
        currency=hit.get("currency"),
        supplier_unit=hit.get("unit"),
        checked_at=checked,
        raw_tariff=dict(
            amount=hit.get("price"),
            basis=hit.get("search_basis"),
            unit=hit.get("unit"),
            currency=hit.get("currency"),
            pack=dict(quantity=hit.get("pack_quantity"), unit=hit.get("pack_unit"))
            if hit.get("pack_quantity")
            else None,
        ),
        availability=hit.get("availability"),
        verified=False,
        selectable=False,
        manual_only=False,
        requires_confirmation=True,
        order_allowed=False,
        is_estimated=True,
        pricing_eligibility="excluded",
        match_method="web",
        status="no_price",
        match_status=check.get("match_status", "insufficient"),
        reason=reason,
        calculation_error=reason,
        reasons=[reason],
        warnings=[reason],
        conflicting_characteristics=check.get("conflicting_characteristics", []),
        unconfirmed_characteristics=check.get("unconfirmed_characteristics", []),
        differences=check.get("differences", []),
        mapper_conflicts=row["automatic"].get("mapper_conflicts", []),
    )


async def _read(client, url: str, region: str, report: dict, fresh: bool) -> dict | None:
    """Сетевые исключения могут содержать адреса, заголовки и служебные данные."""
    checked_at = now()
    try:
        return await client.page(url, region, report["metrics"], fresh=fresh)
    except SourceAccessError as exc:
        checked_at = getattr(exc, "checked_at", None) or checked_at
        detail = str(exc)
        if detail in {"Ответ не является HTML", "Документ вместо карточки товара"}:
            return dict(error=detail, checked_at=checked_at, excluded=True)
        if detail in {"Нет записи страницы", "missing_snapshot"}:
            message = "missing_snapshot"
        elif any(
            term in detail
            for term in ("не является публичным", "не разрешён", "Неподходящий адрес")
        ):
            message = "Недопустимый адрес карточки"
        elif exc.http_status and exc.http_status >= 400:
            message = f"Карточка недоступна · HTTP {exc.http_status}"
        elif "robots.txt" in detail:
            message = "Путь закрыт правилами robots.txt"
        elif "проверка сайта" in detail:
            message = "Сайт требует дополнительной проверки"
        elif "размер" in detail:
            message = "Превышено ограничение размера карточки"
        elif "частоту" in detail:
            message = "Сайт ограничил частоту запросов"
        else:
            message = "Карточка недоступна для проверки"
    except Exception:
        message = "Не удалось загрузить или разобрать карточку"
    report["errors"].append(message)
    return dict(error=message, checked_at=checked_at, unavailable=True)


def _observation(job: dict, row: dict, region: str, hit: dict, data: dict, fresh: bool) -> dict:
    check = {}
    t = None
    card = {}
    try:
        if data.get("error"):
            raise PriceUnavailable(data["error"])
        card = _product(hit, data, row)
        check = check_product(row, card)
        wanted = requested_codes(row)
        codes = wanted["Article"] | wanted["Caption"]
        actual = article(card.get("mpn"))
        if check.get("relation") != "analogue" and (
            any(
                extended_code(code, card["name"]) or (actual and other_execution(code, actual))
                for code in codes
            )
            or (actual and wanted["Article"] and actual not in wanted["Article"])
        ):
            raise PriceUnavailable("Исполнение или артикул производителя отличается от запроса")
        if check.get("relation") == "analogue" and not can_replace(row):
            raise PriceUnavailable("Замена аналогом запрещена")
        t = _tariff(hit, card, fresh)
        card = dict(
            card,
            seller=t.get("seller") or card.get("seller"),
            region=t.get("region") or card.get("region"),
        )
        if hit.get("relation") == "analogue" and not can_replace(row):
            raise PriceUnavailable("Замена аналогом запрещена")
        if hit.get("relation") == "analogue" and check.get("accepted"):
            check = dict(
                check,
                relation="analogue",
                pricing_eligibility="reference_only",
                match_status="preliminary",
            )
        v = quote(job, row, card, t, region, check)
        v["reason"] = " · ".join(
            check.get("reasons", []) or ["Цена и единица подтверждены страницей продавца"]
        )
    except PriceUnavailable as exc:
        if not card:
            raise
        details = dict(
            hit,
            product_name=card["name"],
            article=card.get("mpn") or card.get("sku") or hit.get("article"),
            supplier=card.get("seller") if card.get("seller") != card.get("domain") else None,
        )
        options = card.get("tariffs", [])
        observed = t or (options[0] if options else None)
        if (
            observed
            and observed.get("amount")
            and len(options) == 1
            and not card.get("conflicts")
            and (card.get("tariff_decision") or {}).get("status") not in {"unknown", "ambiguous"}
            and (
                not hit.get("price")
                or (not hit.get("unit") and number(hit["price"]) == number(observed["amount"]))
            )
        ):
            details.update(
                price=observed["amount"],
                search_basis=observed.get("basis"),
                unit=observed.get("unit"),
                currency=observed.get("currency"),
            )
        v = _advice(job, row, details, region, data["checked_at"], str(exc), check)
        if t and not check.get("accepted") and check.get("pricing_eligibility") != "reference_only":
            try:
                projected = indicative_batch(job, row, card, t, region, check)
            except PriceUnavailable as error:
                v["warnings"].append(str(error))
            else:
                v["warnings"].extend(projected.pop("warnings", []))
                v["display_quote"] = projected
        if not v["supplier_name"] and hit.get("supplier"):
            v["warnings"].append(f"Продавец не подтверждён. В выдаче указан {hit['supplier']}")
        if observed:
            # Первое наблюдение для чтения старым клиентом не является выбранным тарифом.
            v["raw_tariff"] = (card.get("tariff_options") or [observed])[0]
            basis = _raw_unit(observed.get("unit"), observed.get("basis"))
            if observed.get("amount") and (
                basis != v["raw_unit"] or number(observed["amount"]) != number(v["raw_price"])
            ):
                v["warnings"].append(
                    f"На странице {observed['amount']} {observed.get('currency') or ''} / {basis or '?'}"
                )
            if card.get("conflicts"):
                prices = list(dict.fromkeys(price for price, _ in card.get("visible", [])))
                if prices:
                    v["warnings"].append(
                        "Суммы на странице без выбора тарифа — " + ", ".join(prices)
                    )
    v.update(
        tariff_options=card.get("tariff_options") or card.get("tariffs", []),
        tariff_decision=card.get("tariff_decision"),
    )
    v["warnings"].extend(tariff_notes(card))
    if surcharges := card.get("surcharges"):
        v["warnings"].extend(surcharges)
        if v["verified"]:
            v.update(status="reference", pricing_eligibility="reference_only", conditional=True)
    pack = v["raw_tariff"].get("pack")
    if pack and pack.get("quantity") and pack.get("unit"):
        v["warnings"].append(f"В упаковке {pack['quantity']} {pack['unit']}")
    v.update(
        _kimi={k: x for k, x in hit.items() if k not in {"snippet", "text", "origins"}},
        evidence=hit.get("evidence"),
        relation=check.get("relation") or ("same" if v["verified"] else "uncertain"),
        differences=list(dict.fromkeys([*v.get("differences", []), *hit.get("differences", [])])),
    )
    if hit.get("reason") and hit["reason"] not in v["warnings"]:
        v["warnings"].append(hit["reason"])
    return v


def _variants(data):
    """Разделяем только самостоятельные тарифы, с доказанной базой цены по каждому."""
    options = data.get("tariffs", [])
    if (data.get("tariff_decision") or {}).get("status") in {"ambiguous", "unknown"}:
        return [data]
    if len(options) < 2 or data.get("rows") or data.get("conflicts"):
        return [data]
    keys = {
        (t.get("basis"), t.get("unit"), t.get("seller"), fingerprint(t.get("pack") or {}))
        for t in options
    }
    if len(keys) != len(options) or any(t.get("restriction") or not t.get("unit") for t in options):
        return [data]
    return [dict(data, tariffs=[t]) for t in options]


def _order(values):
    """Цены сравниваем внутри группы с общей валютой, налогами, регионом и доставкой."""
    groups = {}
    for v in values:
        if not v.get("verified"):
            continue
        key = (
            v.get("relation") == "analogue",
            v.get("match_status") != "exact",
            v.get("pricing_eligibility") == "reference_only",
            v.get("currency"),
            v.get("vat_basis"),
            v.get("region"),
            v["raw_tariff"].get("delivery"),
            v.get("conditional"),
        )
        groups.setdefault(key, []).append(v)
    out = []
    for key in sorted(groups, key=lambda k: k[:3]):
        out.extend(sorted(groups[key], key=lambda v: number(v["total"])))
    return out + [v for v in values if not v["verified"]]


def _reason(data: dict) -> str | None:
    if data.get("error"):
        return data["error"]
    if document_link(data.get("url")):
        return "Документ вместо карточки товара"
    if data.get("non_product") and not (
        data.get("rows") and data["non_product"] == "Страница списка без однозначного исполнения"
    ):
        return data["non_product"]
    if data.get("listing") and not data.get("rows"):
        return "Страница списка без однозначного исполнения"
    return None


def _related(row: dict, v: dict) -> bool:
    """Сохраняем близкое исполнение для сверки, но не посторонний тип товара."""
    if v.get("verified"):
        return True
    if any(re.match(r"Тип изделия\b", c, re.I) for c in v.get("conflicting_characteristics", [])):
        return False

    def terms(value):
        return {
            t[:5]
            for t in re.findall(r"[а-яa-z]{3,}", norm(value))
            if t not in {"гост", "din", "для", "или", "под", "при", "без"}
        }

    expected = terms(row["name"])
    actual = terms(v["product_name"])
    return (
        not expected
        or not actual
        or bool(expected & actual)
        or bool(row.get("article") and norm(row["article"]) == norm(v.get("product_article")))
    )


async def verify(
    client,
    job: dict,
    row: dict,
    region: str,
    offers: list[dict],
    report: dict,
    *,
    fresh: bool = False,
    analysis=None,
) -> list[dict]:
    """Ранг источника сохраняется до отбора. Лимит меню применяется в самом конце."""
    cards = {}
    results = {}
    labels = [None] * len(offers)
    row = dict(row, search_region=region)
    if analysis and not fresh:
        labels = await analysis.classify(row, offers, report["metrics"])
    for rank, (hit, label) in enumerate(zip(offers, labels, strict=True), 1):
        url = hit["url"]
        sources = hit.get("origins") or [dict(rank=rank, mode=report.get("search_mode"))]
        origin = dict(
            url=url,
            row_id=row["row_id"],
            origins=[
                dict(rank=s["rank"], mode=s["mode"], url_hash=s.get("url_hash"), duplicate=i > 0)
                for i, s in enumerate(sources)
            ],
            screening=label,
            recommendation=hit.get("recommendation"),
        )
        if document_link(url) or hit.get("non_product") or label and label["kind"] == "irrelevant":
            reason = (
                "Документ вместо карточки товара"
                if document_link(url)
                else "Ссылка не ведёт на конкретный товар"
                if hit.get("non_product")
                else label["reason"]
            )
            report["pages"].append(dict(origin, verified=False, reason=reason, excluded=True))
            continue
        if url not in cards:
            card = await _read(client, url, region, report, fresh)
            if analysis and card and not _reason(card):
                card = await analysis.extract(row, card, report["metrics"])
            cards[url] = card
        if not (data := cards[url]):
            report["pages"].append(dict(origin, verified=False, reason=report["errors"][-1]))
            continue
        origin.update(checked_at=data.get("checked_at"), final_url=data.get("url"))
        if reason := _reason(data):
            report["pages"].append(
                dict(
                    origin,
                    verified=False,
                    reason=reason,
                    excluded=True,
                    unavailable=bool(data.get("unavailable")),
                )
            )
            continue
        for variant in _variants(data):
            try:
                v = _observation(job, row, region, hit, variant, fresh)
            except PriceUnavailable as exc:
                report["pages"].append(dict(origin, verified=False, reason=str(exc), excluded=True))
                continue
            if not visible_web_offer(v) or not _related(row, v):
                report["pages"].append(
                    dict(
                        origin,
                        verified=False,
                        reason="Нет связанного с запросом товара",
                        excluded=True,
                        product_name=v.get("product_name"),
                    )
                )
                continue
            report["pages"].append(
                dict(
                    origin,
                    verified=v["verified"],
                    reason=v["reason"],
                    relation=v["relation"],
                    match_status=v["match_status"],
                    raw_price=v.get("raw_price"),
                    raw_unit=v.get("raw_unit"),
                    total=v.get("total"),
                    seller=v.get("supplier_name"),
                    product_name=v.get("product_name"),
                    status=v.get("status"),
                    currency=v.get("currency"),
                    warnings=v.get("warnings"),
                    analysis=data.get("analysis"),
                    offer_id=v["offer_id"],
                    raw_tariff=v["raw_tariff"],
                    tariff_options=v["tariff_options"],
                    tariff_decision=v["tariff_decision"],
                )
            )
            results.setdefault(v["offer_id"], v)
    ordered = _order(list(results.values()))
    choices = ordered if fresh else ordered[:WEB_OFFERS_LIMIT]
    ids = {v["offer_id"]: i for i, v in enumerate(choices, 1)}
    for page in report["pages"]:
        page["menu_rank"] = ids.get(page.get("offer_id"))
        page["decision"] = (
            "excluded" if page.get("excluded") else "shown" if page["menu_rank"] else "rank_limit"
        )
    return choices
