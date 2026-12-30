# app/domain/specification_selection.py
"""Сведение независимых проверок до чтения тарифов. Стоимость не разрешает противоречия."""

import re

from app.domain.specification_article_codes import article, extended_code, valid_code, whole
from app.domain.specification_characteristic_matching import canonical
from app.domain.specification_inputs import prepare

_RESTRICTED = re.compile(
    r"\b(?:только данн|без (?:замен|аналог)|(?:замен|аналог|эквивалент)\w* "
    r"(?:не (?:допуска|разреш|предлаг)|запрещ|недопуст)|строго по артикулу)"
)


def name_input(row: dict, feature: dict) -> tuple[dict, dict]:
    """Отдельная проекция уже проверенных фактов. Модель и числовые требования остаются."""
    decision = feature.get("article_decision") or {}
    search = dict(row, article="", explicit_article=bool(row.get("article")))
    if row.get("article") and (feature.get("profile") or {}).get("kind") == "преобразователь":
        # Поиск по названию остаётся независимым от N. Для проверки исполнения
        # выбранного привода сохраняем полное обозначение до удаления из C.
        search["comparison_article"] = row["article"]
    if "thermo" in feature.get("query", {}):
        feature = prepare(row, [])
    data = {
        k: feature[k]
        for k in (
            "verified",
            "profile",
            "family",
            "requirements",
            "comparison",
            "characteristics",
            "hint_products",
        )
        if k in feature
    }
    if "characteristics" not in data:
        data.update(prepare(search, []))
    data["characteristics"] = [
        f
        for f in data["characteristics"]
        if f["name"] != "Артикул" and f.get("source") != "Article"
    ]
    # Не превращаем предполагаемый код в обязательное обозначение. Размеры,
    # модели, серии и явно заданное исполнение проверяются как и раньше.
    weak = {r["code"] for r in decision.get("codes", ()) if valid_code(r["code"])}
    if row.get("article") and valid_code(article(row["article"])):
        weak.add(article(row["article"]))
    if weak:
        protected = {
            article(f["value"])
            for f in data["verified"]
            if f["name"] not in {"Артикул", "Обозначение"}
        }
        weak -= protected
        comparison = data["comparison"]
        data["comparison"] = dict(
            comparison,
            residual=[s for s in comparison.get("residual", ()) if article(s) not in weak],
        )
        if (
            row.get("article")
            and article(row["article"]) in weak
            and valid_code(article(row["article"]))
        ):
            # Убираем лишь отдельное вхождение того же ключа, без потери исходной строки.
            stripped = re.sub(
                r"(?<![\w./+-])" + re.escape(row["article"]) + r"(?![\w/+.-])",
                " ",
                row["name"],
                flags=re.I,
            ).strip()
            if stripped:
                search["name"] = stripped
    return search, data


def _same_description(row: dict, title: str, code: str) -> bool:
    """Полное совпадение описаний помогает показать вариант при неизвестном словарю типе."""
    if not code:
        return False

    def plain(text, token):
        text = article(text)
        if token and whole(token, text):
            text = text.replace(token, " ")
        return canonical(text).strip(" .,")

    requested = plain(row["name"], article(row.get("article")))
    actual = plain(title, article(code))
    return (
        len(actual.split()) >= 3
        and any(c.isdigit() for c in actual)
        and requested in {actual, canonical(title)}
    )


def _alternative(check: dict, reason: str, *, reference: bool) -> None:
    check.update(
        accepted=False,
        order_allowed=False,
        requires_confirmation=True,
        match_status="insufficient" if check["match_status"] != "conflict" else "conflict",
        pricing_eligibility="reference_only" if reference else "excluded",
        relation="analogue",
    )
    for field in ("reasons", "differences"):
        check[field] = list(dict.fromkeys([reason, *check.get(field, ())]))


def _both(primary: dict, check: dict) -> dict:
    """Сохраняем обе проверки. Отсутствие сведений в общем поиске не опровергает MPN."""
    result = dict(primary, found_by=[*primary["found_by"], "name"], name_check=check)
    conflicts = check.get("conflicting_characteristics", [])
    if conflicts and primary["accepted"] and not primary.get("thermo_query"):
        result.update(conflicting_characteristics=list(conflicts), match_status="conflict")
        _alternative(result, " · ".join(conflicts), reference=False)
    return result


def _allowed(match, rejected):
    if not match or not rejected or len(match) < 4:
        return match
    groups = [[match[0], match[2], match[3]], *(match[4] if len(match) > 4 else [])]
    remaining = []
    for pid, rank, allowed in groups:
        ids = [oid for oid in allowed if oid not in rejected]
        if ids or not allowed:
            remaining.append([pid, rank, ids])
    if not remaining:
        return None
    pid, rank, ids = remaining[0]
    return [pid, match[1], rank, ids, remaining[1:]]


def _seller_code(explicit: str, check: dict, name: str) -> str | None:
    actual = check.get("found_article")
    # Суффикс продавца влияет только на порядок альтернатив, не на точность MPN.
    if explicit and valid_code(article(explicit)):
        title = check.get("supplier_title") or name
        extension = extended_code(article(explicit), title)
        if extension and re.fullmatch(r"[а-яa-z]{1,6}", extension[len(article(explicit)) :]):
            if not any("Не подтверждён бренд" in s for s in check.get("reasons", ())):
                check["article_evidence"] = "variant"
            if not actual:
                actual = check["found_article"] = extension
        elif not actual and whole(article(explicit), title):
            actual = check["found_article"] = explicit
    return actual


def _scale(title: str) -> tuple[str, str] | None:
    """Различаем диапазоны термометров, даже если прайс сообщает лишь верх шкалы."""
    if "термометр" not in title.casefold():
        return None
    match = re.search(
        r"(?<![\d.,])(?:([+-]?\d+)\s*(?:…|\.{2,3}|-|(?=\+))\s*)?\+?(\d+)\s*°?\s*[сc]\b",
        article(title),
    )
    return (match[1] or "", match[2]) if match else None


def _review_alternative(
    row: dict, name: str, check: dict, actual: str | None, configured: bool, requested: str
) -> None:
    required = _scale(row["name"])
    scale = _scale(check.get("supplier_title") or name)
    if (
        required
        and scale
        and (required[1] != scale[1] or (required[0] and scale[0] and required[0] != scale[0]))
    ):
        check["replacement_blocked"] = True
        _alternative(check, "Не совпадает диапазон измерения", reference=False)
        return
    confirmed = check["accepted"] or check.get("pricing_eligibility") == "reference_only"
    if (
        not confirmed
        and not configured
        and not check.get("conflicting_characteristics")
        and check.get("source_conflicts") == ["Недостаточно исходных признаков"]
        and not row.get("note")
        and _same_description(row, name, actual)
    ):
        check["confirmed_roles"] = [*check.get("confirmed_roles", ()), "designation"]
        confirmed = True
    if check.get("conflicting_characteristics") or (
        not confirmed and "type" not in check.get("confirmed_roles", ())
    ):
        check["replacement_blocked"] = True
    if confirmed and not check.get("replacement_blocked"):
        reason = (
            "Требуется проверка исполнения"
            if configured
            else f"Запрошен {requested}, найден {actual or 'товар без подтверждённого артикула'}"
            if requested
            else "Требуется подтверждение замены"
        )
        _alternative(check, reason, reference=not configured)


def combine(row: dict, feature: dict, primary, named: list, choice):
    """Один offer_id в пределах товара. Решение об автоподборе не определяет состав меню."""
    decision = feature.get("article_decision") or {}
    configured = "thermo" in feature.get("query", {})
    explicit = row.get("article")
    codes = [v["value"] for v in decision.get("codes", ())]
    requested = explicit or ", ".join(codes)
    source = "configuration" if configured else "Article" if explicit else "Caption"
    strict = bool(primary or explicit or configured)
    forbidden = _RESTRICTED.search(canonical(row["name"] + " " + (row.get("note") or "")))
    by_id = {}
    checks = {}
    rejected = set()
    for c in feature.get("article_candidates", ()):
        by_id[c["product_id"]] = dict(c, offers=[])
        for o in c["offers"]:
            original = dict(o, found_by=[source])
            if forbidden and not o["accepted"] and o.get("conflicting_characteristics"):
                original["replacement_blocked"] = True
            checks[c["product_id"], o["id"]] = original
    for c in named:
        pid = c["product_id"]
        group = by_id.setdefault(pid, dict(c, offers=[]))
        group.update(score=c.get("score"), source=c.get("source"))
        for candidate in c["offers"]:
            oid = candidate["id"]
            original = checks.get((pid, oid))
            if original:
                if (
                    not strict
                    and candidate["accepted"]
                    and not original.get("conflicting_characteristics")
                ):
                    checks[pid, oid] = dict(
                        candidate, found_by=[source, "name"], code_check=original
                    )
                    continue
                both = _both(original, candidate)
                if not both["accepted"]:
                    rejected.add(oid)
                checks[pid, oid] = both
                continue
            check = dict(candidate, found_by=["name"])
            checks[pid, oid] = check
            if forbidden and (strict or check.get("relation") == "analogue"):
                check["replacement_blocked"] = True
                _alternative(check, "Замена запрещена", reference=False)
                rejected.add(oid)
            elif strict:
                actual = check.get("found_article")
                if explicit and feature.get("profile"):
                    actual = _seller_code(explicit, check, c["name"])
                _review_alternative(row, c["name"], check, actual, configured, requested)
                # При точном совпадении не дополняем меню неподтверждённым исполнением.
                # Неизвестные параметры самого точного товара этот фильтр не затрагивает.
                if primary and check.get("pricing_eligibility") == "excluded":
                    check["replacement_blocked"] = True
    for (pid, _), check in checks.items():
        check["requested_article"] = requested or None
        check["found_article"] = check.get("found_article") or check.get("execution", {}).get("MPN")
        by_id[pid]["offers"].append(check)
    feature["candidates"] = list(by_id.values())
    if rejected and primary and not _allowed(primary, rejected):
        decision.update(
            kind="conflict",
            summary=decision.get("summary", "")
            + " · Противоречие при проверке технических требований",
        )
    return _allowed(primary if strict else choice, rejected)
