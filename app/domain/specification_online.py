# app/domain/specification_online.py
"""Очередь наблюдений, независимый выбор и сравнение стоимости запрошенной партии."""

from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4


def now():
    return datetime.now(UTC).isoformat()


def has_local_offer(row: dict, state: dict) -> bool:
    """Учитываем только текущий выбор и товары из видимой части реестра."""
    selected = state.get("updates", {}).get(row["row_id"], {}).get("price", row["automatic"])
    for item in (selected, *row.get("choices", []), row.get("nearest")):
        if not item or item.get("source_type") == "web" or item.get("web_offer_url"):
            continue
        name = (item.get("product_name") or "").strip().casefold()
        if (
            item.get("product_id")
            or item.get("offer_id")
            or name not in ("", "цена не найдена", "без цены", "—")
        ):
            return True
    return False


def schedule(rows, state, mode, region, key=None):
    """Фиксируем строки до группировки, резервов и чтения кеша. Один запрос не расширяет очередь."""
    todo = {}
    run = str(uuid4())
    failed = False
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
            # В режиме «все» (в том числе 1С) выборка не зависит от результата извлечения.
            # При аварии самого расчёта schedule не вызывается вообще.
            failed |= mode == "no_local_offers" and bool(row.get("local_error")) and key is None
    state["web"] = dict(
        provider="kimi",
        pipeline=2,
        status="paused" if failed else "running" if todo else "completed",
        mode=mode,
        single=key is not None,
        region=region,
        todo=todo,
        row_ids=list(todo),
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


def cancel(state):
    job = state.get("web")
    if job and job["todo"]:
        job.update(status="cancelled", finished_at=now(), todo={}, paused=None, inflight=[])


def display_job(state):
    if not (job := state.get("web")):
        return None
    return {k: v for k, v in job.items() if k not in ("todo", "inflight", "row_ids")}


def websites(row, state):
    return state.get("online", {}).get(row["row_id"], {}).get("choices", [])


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
        web_status="running" if k in state.get("web", {}).get("todo", {}) else result.get("status"),
        web_reason=result.get("reason"),
        web_nearest=result.get("nearest"),
    )


def record(state, key, task, report, filename):
    """На диск в журнале попадает полная проверка, в текущее состояние только компактный результат."""
    job = state["web"]
    if job["todo"].get(key) != task or state["status"] == "approved":
        return False
    previous = state["online"].get(key, {})
    choices = report["choices"]
    active = state["updates"].get(key, {}).get("price", {})
    if active.get("source_type") != "web":
        remembered = state.get("sides", {}).get(key, {}).get("web")
        active = next((v for v in previous.get("choices", []) if v["offer_id"] == remembered), {})
        if active:
            active = next((v for v in choices if v["offer_id"] == remembered), active)
    if active:
        others = [v for v in choices if v["offer_id"] != active["offer_id"]]
        choices = [active, *others[:2]]
    state["online"][key] = dict(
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
