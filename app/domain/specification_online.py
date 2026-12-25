# app/domain/specification_online.py
"""Очередь наблюдений, независимый выбор и сравнение стоимости запрошенной партии."""

import re
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from app.domain.specification_offers import safe_url

WEB_OFFERS_LIMIT = 5
ONEC_WEB_MODE = "no_local_offers"
SEARCH_RULES = "seller-menu-5"
_DOCUMENT = re.compile(
    r"\.(?:pdf|docx?|xlsx?|xlsm|pptx?|od[stp]|rtf|djvu|epub|zip|rar|7z|csv|xml|jpe?g|png|webp|svg)(?:$|[/;])",
    re.I,
)
_EMPTY = {
    "",
    "цена не найдена",
    "без цены",
    "нет предложений",
    "не проверялось",
    "карточка продавца",
    "подходящих предложений нет",
    "—",
    "-",
}


def document_link(url: str | None) -> bool:
    """Расширение файла в пути, без GET-параметров и якоря."""
    try:
        path = urlsplit(url or "").path
    except ValueError:
        return False
    for _ in range(4):
        decoded = unquote(path)
        if decoded == path:
            break
        path = decoded
    return bool(_DOCUMENT.search(path.rstrip()))


def visible_local_offer(offer: dict | None) -> bool:
    """Ближайшая карточка без цены тоже видна. Один ID тарифа ещё не доказывает наличие товара."""
    return bool(
        offer
        and offer.get("source_type") != "web"
        and not offer.get("web_offer_url")
        and offer.get("refresh_status") != "withdrawn"
        and (
            offer.get("product_id")
            or (offer.get("product_name") or "").strip().casefold() not in _EMPTY
        )
    )


def visible_web_offer(offer: dict | None) -> bool:
    """Включая сохранённые меню до введения фильтра страниц и ошибок доступа."""
    if not offer or offer.get("refresh_status") == "withdrawn":
        return False
    url = safe_url(offer.get("web_offer_url") or offer.get("source_url"))
    name = (offer.get("product_name") or "").strip().casefold()
    if not url or document_link(url) or name in _EMPTY:
        return False
    if re.match(
        r"^(?:инструкция|руководство по|документация|каталог товаров|captcha|доступ ограничен)\b",
        name,
    ):
        return False
    reason = offer.get("calculation_error") or offer.get("reason") or ""
    return not reason.startswith(
        (
            "Карточка недоступна",
            "Путь закрыт правилами",
            "Сайт требует дополнительной проверки",
            "Превышено ограничение размера",
            "Сайт ограничил частоту",
            "Не удалось загрузить",
            "Перенаправление на другую",
            "Ссылка не ведёт",
            "Страница списка",
            "Не удалось определить конкретное исполнение",
            "Не найдена однозначная строка таблицы",
        )
    )


def now():
    return datetime.now(UTC).isoformat()


def has_local_offer(row: dict, state: dict) -> bool:
    """Учитываем только текущий выбор и товары из видимой части реестра."""
    selected = state.get("updates", {}).get(row["row_id"], {}).get("price", row["automatic"])
    quotes = state.get("quotes", {}).get(row["row_id"], {})
    return any(
        visible_local_offer(item | quotes.get(item.get("offer_id"), {}))
        for item in (selected, *row.get("choices", []), row.get("nearest"))
        if item
    )


def schedule(rows, state, mode, region, key=None):
    """Фиксируем строки до группировки, резервов и чтения кеша. Один запрос не расширяет очередь."""
    todo = {}
    run = str(uuid4())
    failed = False
    reasons = {}
    for row in rows:
        k = row["row_id"]
        if key is not None:
            include = k == key
        elif mode == "no_local_offers":
            include = not has_local_offer(row, state)
        elif mode == "all":
            include = True
        else:
            p = state["updates"].get(k, {}).get("price", row["automatic"])
            include = (
                not p["total"]
                or mode == "unconfirmed"
                and (p["requires_confirmation"] or p["match_status"] != "exact")
            )
        if include:
            todo[k] = dict(run=run, region=region)
            failed |= bool(row.get("local_error")) and key is None
        if key is not None:
            reasons[k] = "single" if include else "other_row"
        elif include:
            reasons[k] = "local_error" if row.get("local_error") else mode
        else:
            reasons[k] = "local_offer" if mode == "no_local_offers" else "skipped"
    state["web"] = dict(
        provider="kimi",
        pipeline=2,
        status="paused" if failed else "running" if todo else "completed",
        mode=mode,
        single=key is not None,
        region=region,
        todo=todo,
        row_ids=list(todo),
        reasons=reasons,
        started_at=now(),
        total=len(todo),
        skipped=0 if key is not None else len(rows) - len(todo),
        processed=0,
        errors=0,
        metrics={} if todo else dict(unique_queries=0, cache_hits=0),
        finished_at=None if todo else now(),
    )
    if failed:
        state["web"]["paused"] = (
            "Ошибка локального подбора. Проверьте строки перед продолжением платного поиска."
        )
    state.setdefault("online", {})


def first_web_run(job: dict, state: dict) -> bool:
    """У старых заданий и у сайта остаётся локальный automatic."""
    return bool(
        job.get("actor") == "1c"
        and job["parameters"].get("web_snapshot")
        and not state.get("automatic_publication")
        and not state.get("partial_web")
    )


def web_completed(state: dict) -> bool:
    """Пустая очередь сама по себе не подтверждает завершение обработки."""
    web = state.get("web", {})
    return (
        web.get("status") == "completed"
        and not web.get("todo")
        and not web.get("inflight")
        and web.get("processed") == web.get("total")
    )


def cancel(state):
    job = state.get("web")
    if job and job["todo"]:
        job.update(status="cancelled", finished_at=now(), todo={}, paused=None, inflight=[])


def display_job(state):
    if not (job := state.get("web")):
        return None
    return {k: v for k, v in job.items() if k not in ("todo", "inflight", "row_ids", "reasons")}


def _archived(state):
    return state.get("status") == "approved" and not state.get("display_version")


def websites(row, state):
    choices = state.get("online", {}).get(row["row_id"], {}).get("choices", [])
    if _archived(state):
        return choices[:WEB_OFFERS_LIMIT]
    return [v for v in choices if visible_web_offer(v)][:WEB_OFFERS_LIMIT]


def suggested(row, state):
    local = row["automatic"]
    if local["total"]:
        return local
    return next(
        (
            v
            for v in websites(row, state)
            if v.get("total")
            and v.get("verified", True)
            and v["status"] != "reference"
            and v.get("pricing_eligibility") != "reference_only"
        ),
        local,
    )


def comparison(a, b):
    """Сравниваем суммы, а не тарифы. Неизвестный НДС не даёт оснований выбрать победителя."""
    if (
        not a
        or not b
        or not a.get("total")
        or not b.get("total")
        or a.get("verified") is False
        or b.get("verified") is False
    ):
        return dict(status="single", winner=None, reason="Недостаточно двух применимых цен")
    reason = None
    if a["currency"] != b["currency"]:
        reason = "Разные валюты"
    elif not all(p.get("vat_comparable") for p in (a, b)) or a["vat_basis"] != b["vat_basis"]:
        reason = "Различается или не подтверждён НДС"
    elif any(
        p.get("pricing_eligibility") == "excluded"
        or p.get("conflicting_characteristics")
        or p.get("source_conflicts")
        for p in (a, b)
    ):
        reason = "Разные технические требования"
    elif any(p.get("conditional") or p.get("region_mismatch") for p in (a, b)):
        reason = "Условия тарифа или регион не подтверждены"
    elif any(p.get("split_delivery") for p in (a, b)) and bool(a.get("split_delivery")) != bool(
        b.get("split_delivery")
    ):
        reason = "Нужно согласовать состав отрезков"
    elif any(
        p.get("unit_changed") and not p.get("pack_size") and not p.get("actual_quantity")
        for p in (a, b)
    ):
        reason = "Неизвестно содержимое упаковки"
    delivery = [v.get("agreed_delivery") for v in (a, b)]
    if not reason and delivery.count(None) == 1:
        reason = "Разный состав затрат"
    if reason:
        return dict(status="incomparable", winner=None, reason="Цены несопоставимы. " + reason)
    totals = [Decimal(p["total"]) for p in (a, b)]
    if None not in delivery:
        totals = [x + Decimal(y) for x, y in zip(totals, delivery, strict=True)]
    diff = totals[0] - totals[1]
    return dict(
        status="different" if diff else "equal",
        winner="local" if diff < 0 else "web" if diff > 0 else None,
        difference=str(abs(diff)),
        currency=a["currency"],
        estimated=any(
            v.get("is_estimated") or v["pricing_eligibility"] == "reference_only" for v in (a, b)
        ),
        reason="Без доставки" if None in delivery else "С согласованной доставкой",
    )


def sides(row, state, entry, local):
    k = row["row_id"]
    result = state.get("online", {}).get(k, {})
    p = entry["price"]
    selection = (
        "web"
        if p.get("source_type") == "web"
        else "local"
        if p["total"]
        else "cleared"
        if entry["source"] == "cleared"
        else None
    )
    memory = state.get("sides", {}).get(k, {})

    def ordered(seq, side):
        active = p["offer_id"] if side == selection else memory.get(side)
        return sorted(seq, key=lambda x: x["offer_id"] != active)

    a = ordered(local, "local")
    b = ordered(websites(row, state), "web")
    status = result.get("status")
    reason = result.get("reason")
    nearest = result.get("nearest")
    if not _archived(state):
        if not visible_web_offer(nearest):
            nearest = None
        if not b and result.get("choices"):
            status = "empty"
            reason = (
                "Подходящих предложений нет. В сохранённой выдаче нет доступных карточек товара"
            )
    return dict(
        choices=a,
        web_choices=b,
        selected_source=selection,
        needs_source=bool(
            (selection == "web" or (a and any(v.get("selectable") and v.get("total") for v in b)))
            and p["total"]
            and entry["source"] == "automatic"
            and state["status"] != "approved"
        ),
        comparison=comparison(a[0] if a else None, b[0] if b else None),
        web_status="running" if k in state.get("web", {}).get("todo", {}) else status,
        web_reason=reason,
        web_nearest=nearest,
    )


def pinned_choices(state, key, choices):
    """Ручной выбор остаётся первым, даже если его нет в новой выдаче."""
    previous = state["online"].get(key, {})
    active = state["updates"].get(key, {}).get("price", {})
    if active.get("source_type") != "web":
        remembered = state.get("sides", {}).get(key, {}).get("web")
        active = next((v for v in previous.get("choices", []) if v["offer_id"] == remembered), {})
        if active:
            active = next((v for v in choices if v["offer_id"] == remembered), active)
    if active and (not active.get("web_offer_url") or visible_web_offer(active)):
        others = [v for v in choices if v["offer_id"] != active["offer_id"]]
        return [active, *others[: WEB_OFFERS_LIMIT - 1]]
    return choices[:WEB_OFFERS_LIMIT]


def record(state, key, task, report, filename):
    """На диск в журнале попадает полная проверка, в текущее состояние только компактный результат."""
    job = state["web"]
    if job["todo"].get(key) != task or state["status"] == "approved":
        return False
    previous = state["online"].get(key, {})
    choices = pinned_choices(state, key, report["choices"])
    state["online"][key] = dict(
        rules=SEARCH_RULES,
        status=report["status"],
        reason=report["reason"],
        choices=choices,
        nearest=report.get("nearest"),
        files=[*previous.get("files", []), filename],
    )
    job["processed"] += 1
    job["errors"] += report["status"] in {"error", "partial"}
    for k, n in report["metrics"].items():
        job["metrics"][k] = job["metrics"].get(k, 0) + n
    del job["todo"][key]
    if not job["todo"]:
        job.update(status="completed", finished_at=now())
    if previous.get("choices") != choices and (previous.get("choices") or choices):
        state.update(revision=state["revision"] + 1, status="draft")
    return True
