# app/domain/adl_matching.py
"""Сведение исполнений и проверка связей только внутри каталога АДЛ, без выбора тарифа."""

import re
from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal

from app.domain.catalog import fingerprint, normalized

type Index = tuple[dict[str, list[dict]], dict[str, list[dict]]]

_ADL = re.compile(r"[A-Z]{2}\d{2}[A-Z0-9](\d+)")
_DASH = str.maketrans("‐‑‒–—−", "------")
_LOOKALIKES = str.maketrans("авекмнорстх", "abekmhopctx")
_NUM = r"\d+(?:[.,]\d+)?"
_MARKS = {
    "DN": rf"\b(?:dn|ду)\s*({_NUM})",
    "PN": rf"\b(?:[pр]n|ру)\s*({_NUM})",
    "IP": r"\bip\s*(\d{2})",
    "Тмакс": rf"\b[tт]\s*(?:макс|мах|max)\.?\s*=?\s*([+-]?{_NUM})",
    "кВт": rf"(?<![\d.,])({_NUM})\s*квт\b",
    "В": r"(?<!\d)(\d{3})\s*в\b",
    "Фазы": r"(?<!\d)([13])\s*[xх×]\s*\d{3}",
    "А": rf"(?<![\d.,])({_NUM})\s*а\b",
}
_HEADERS = {
    "DN": r"^(?:dn|ду|условный проход)\b",
    "PN": r"^(?:[pр]n|ру|номинальное давление)\b",
    "IP": r"^(?:ip|степень защиты)\b",
    "Тмакс": r"^(?:темп\. до|[tт]макс|максимальная температура)",
    "кВт": r"^(?:ном\. )?мощность",
    "А": r"^(?:номинальный ток|iном)\b",
    "Напор": r"^(?:макс\.? )?напор",
    "Расход": r"^(?:макс\.? )?рас-? ?ход",
    "Kvs": r"^kvs",
    "Материал": r"^материал(?: корпуса)?$",
    "Присоединение": r"^(?:тип )?присоединени[ея]$",
    "Настройка": r"^(?:рнастр|давление настройки)",
    "Габариты": r"^габарит",
    "Схема управления": r"^схема управления",
    "Количество насосов": r"^количество насосов",
    "Питание": r"^(?:напряжение|напр\.)",
}


def _token(value: object) -> str:
    return "".join(str(value or "").upper().split())


def candidate_index(rows: Iterable[dict]) -> Index:
    """Первичный индекс сохраняет повторные строки и значащие нули кодов."""
    exact, numbers = defaultdict(list), defaultdict(list)
    for row in rows:
        sku = _token(row.get("sku"))
        if sku:
            exact[sku].append(row)
        code = _token(row.get("code"))
        if code.isdigit():
            numbers[code].append(row)
        match = _ADL.fullmatch(sku)
        suffix = match[1] if match else sku
        if suffix.isdigit() and suffix != code:
            numbers[suffix].append(row)
    return exact, numbers


def candidates(promo: dict, index: Index) -> list[dict]:
    """Полный артикул исключает переход к слабому совпадению даже при пустом ответе."""
    exact, numbers = index
    if sku := _token(promo.get("sku")):
        return exact.get(sku, [])
    code = _token(promo.get("code"))
    rows = numbers.get(code, [])
    direct = [r for r in rows if code in (_token(r.get("code")), _token(r.get("sku")))]
    return direct or [r for r in rows if not r.get("code")]


def _norm(value: object) -> str:
    value = normalized(value).translate(_DASH)
    return re.sub(r"(?<=\d),(?=\d)", ".", value)


def _compact(value: str) -> str:
    return re.sub('[«»"® ]', "", _norm(value)).strip(".,").translate(_LOOKALIKES)


def _number(value: str) -> str:
    return format(Decimal(value.replace(",", ".")).normalize(), "f")


def _parameter(field: str, raw: str) -> str:
    value = _norm(raw)
    if field == "DN":
        value = re.sub(r"^(dn|ду)\s*", "", value)
        value = re.sub(r"\s+(?:м/ф|р/р|ф/ф|с/с)$", "", value)
    if field == "Присоединение":
        value = {"фланец": "ф/ф", "резьба": "р/р"}.get(value, value)
    if field == "IP":
        value = value.removeprefix("ip").strip()
    if match := re.fullmatch(rf"([+-]?{_NUM})\s*(квт|°[сc]|бар|мм|а|м|м3/ч)?", value):
        return _number(match[1])
    return value.replace(" ", "")


def _attributes(row: dict) -> dict:
    if "attributes" in row:
        return row["attributes"]
    return {k: v for k, v in row.get("fields", {}).values() if k}


def _facts(row: dict) -> dict[str, str]:
    """Для сравнения берём параметры выбранной строки, не диапазоны соседних серий."""
    text = _norm(row["name"])
    facts = {}
    for key, value in _attributes(row).items():
        if _norm(value) in {"", "-", "по запросу"}:
            continue
        header = _norm(key)
        if header.startswith(("напряжение", "напр.")):
            text += " " + _norm(value)
        for field, regex in _HEADERS.items():
            if re.search(regex, header):
                facts[field] = _parameter(field, value)
                break
    for field, pattern in _MARKS.items():
        if match := re.search(pattern, text):
            facts.setdefault(field, _number(match[1]))
    for key, field in (("flow", "Расход"), ("head", "Напор")):
        if row.get(key):
            facts[field] = _parameter(field, row[key])
    return facts


def _model(row: dict) -> str:
    """Обрезаем только распознанные служебные слова и значения с единицами."""
    name = _norm(row["name"])
    name = re.sub(
        r"^(?:(?:гранпамп\s+)?насос\s+(?:циркуляционный\s+)?|шаровой кран\s+|фильтр сетчатый\s+)",
        "",
        name,
    )
    name = re.split(
        rf"(?:^|[ ,])(?:{_NUM}\s*квт\b|[13]\s*[хx×]\s*\d{{3}}|(?:dn|pn|ду|ру)\s*\d)", name
    )[0]
    return _compact(name)


def _same_model(base: dict, promo: dict, facts: dict) -> bool:
    model = _model(base)
    marked = re.fullmatch(r"[a-zа-я]{2,}(?:[-/][a-zа-я]+)+", model)
    if not model or not (any(c.isdigit() for c in model) or marked):
        return False
    description = _model(promo)
    if model == description:
        return True
    if promo.get("kind") == "pump":
        # В записи моноблочного насоса через дробь может стоять мощность двигателя.
        if "кВт" in facts:
            return (
                description == f"{model}/{facts['кВт']}" or model == f"{description}-{facts['кВт']}"
            )
        return False
    text = _norm(promo["name"]).translate(_LOOKALIKES)
    pattern = r"\s*".join(map(re.escape, model))
    return bool(re.search(rf"(?<![\w./-]){pattern}(?![\w/-]|\.\w)", text))


def _unit(row: dict) -> str:
    return _norm(row.get("unit")).rstrip(".")


def _difference(base: dict, promo: dict) -> str:
    facts, checks = _facts(base), _facts(promo)
    if base.get("code") and promo.get("code") and _token(base["code"]) != _token(promo["code"]):
        return "Не совпадает подтверждённый код АДЛ"
    for key in sorted(facts.keys() & checks.keys()):
        if facts[key] != checks[key]:
            return f"{key} в XLSX {facts[key]}, в PDF {checks[key]}"
    if not _same_model(base, promo, facts):
        return "Не подтверждено полное обозначение"
    if not _unit(promo) or not _unit(base):
        return "Не подтверждена единица продажи"
    if _unit(base) != _unit(promo):
        return "Разные единицы продажи"
    return ""


def _base_keys(rows: list[dict]) -> dict[int, str]:
    """Одно исполнение может встретиться в книгах с разным набором колонок."""
    groups = defaultdict(list)
    for row in rows:
        sku = _token(row.get("sku"))
        facts = _facts(row)
        name = _norm(row["name"])
        if not sku:
            facts.update(
                {
                    _norm(k): _norm(v)
                    for k, v in _attributes(row).items()
                    if not re.search(r"срок|наличие|склад|артикул|цена", k, re.I)
                }
            )
        else:
            name = re.sub(r"^фильтр сетчатый\s+", "", name)
            # Вторая книга может дублировать DN в суффиксе модели фильтра или вентиля.
            if re.fullmatch(r"(?:is|kv|rd)\d+[a-z]*-\d{3}", name) and str(
                int(name[-3:])
            ) == facts.get("DN"):
                name = name[:-4]
        optional = {k: facts.pop(k) for k in ("Материал", "Присоединение") if k in facts}
        signature = fingerprint((sku, _compact(name), facts, _unit(row)))
        groups[signature].append((row, optional))
    keys = {}
    for signature, records in groups.items():
        extra = defaultdict(set)
        for _, optional in records:
            for k, value in optional.items():
                extra[k].add(value)
        # При конфликте дополнительных признаков неполную строку нельзя отнести
        # ни к одному из вариантов. Порядок обхода книг на ключ не влияет.
        conflict = any(len(values) > 1 for values in extra.values())
        for row, optional in records:
            keys[id(row)] = "adl-" + (fingerprint((signature, optional)) if conflict else signature)
    return keys


def _origin(row: dict) -> tuple:
    return (row.get("stamp", ""), row.get("series", ""), str(row.get("line_id", "")))


def _base_offer(rows: list[dict], key: str, problems: list[dict]) -> dict:
    rows.sort(key=_origin, reverse=True)
    base = rows[0]
    prices = {
        (r["status"], Decimal(str(r.get("net") or 0)), r.get("currency"))
        for r in rows
        if r.get("stamp") == base.get("stamp")
    }
    if len(prices) > 1:
        problems.append(_problem(base, "Расхождение цен базовых строк одной даты", [key]))
        base = {**base, "net": None, "status": "review"}
    return {"key": key, "base": base, "bases": rows, "promos": []}


def _standalone(row: dict) -> bool:
    if not (_unit(row) and row.get("quantity") and Decimal(str(row["quantity"])) > 0):
        return False
    if not any(c.isdigit() for c in _model(row)):
        return False
    facts = _facts(row)
    if row.get("kind") == "pump" and row.get("code"):
        return {"Напор", "Расход", "В", "кВт"} <= facts.keys()
    return bool(row.get("sku") and {"кВт", "А"} <= facts.keys())


def _problem(row: dict, reason: str, keys: list[str]) -> dict:
    source = {k: row.get(k) for k in ("series", "line_id", "page", "code", "sku", "name")}
    return {**source, "reason": reason, "candidates": sorted(keys)}


def _choose(options: dict[str, dict], promo: dict, by_name: bool) -> tuple[str | None, str]:
    decisions = {k: _difference(base, promo) for k, base in options.items()}
    if by_name:
        # При другом коде совпадение одной мощности или одного размера не даёт
        # права не учитывать неизвестные в обычной книге параметры спецпрайса.
        checks = _facts(promo)
        for key, base in options.items():
            if not decisions[key] and (not checks or checks.keys() - _facts(base).keys()):
                decisions[key] = "Не все параметры подтверждены при поиске без связи по коду"
    accepted = [k for k, issue in decisions.items() if not issue]
    if len(accepted) == 1:
        return accepted[0], ""
    if accepted:
        return None, "Несколько исполнений"
    return None, " · ".join(
        sorted(set(decisions.values()))
    ) or "Недостаточно данных для самостоятельного предложения"


def reconcile(bases: list[dict], promos: list[dict]) -> tuple[list[dict], list[dict]]:
    """Одна запись на исполнение. Проверенные акции остаются независимыми публикациями."""
    groups = defaultdict(list)
    by_model = defaultdict(list)
    index = candidate_index(bases)
    keys = _base_keys(bases)
    products, problems = {}, []
    for row in bases:
        groups[keys[id(row)]].append(row)
        by_model[_model(row)].append(row)
    for key, rows in groups.items():
        products[key] = _base_offer(rows, key, problems)

    designs = defaultdict(set)
    for promo in promos:
        if code := _token(promo.get("code")):
            designs[code].add(
                fingerprint((_model(promo), _unit(promo), _facts(promo), _token(promo.get("sku"))))
            )
    for promo in sorted(promos, key=_origin, reverse=True):
        matches = candidates(promo, index)
        sku, code = _token(promo.get("sku")), _token(promo.get("code"))
        by_name = not matches and not sku
        if by_name:
            matches = by_model.get(_model(promo), [])
        options = {keys[id(r)]: products[keys[id(r)]]["base"] for r in matches}
        if promo.get("status") != "candidate" or not promo.get("net"):
            problems.append(_problem(promo, "Строка не прошла проверку PDF", list(options)))
            continue
        if manual := promo.get("manual_key"):
            chosen = products.get(manual)
            if (
                chosen
                and chosen["base"]
                and _unit(chosen["base"])
                and _unit(promo) in ("", _unit(chosen["base"]))
            ):
                chosen["promos"].append({**promo, "unit": chosen["base"]["unit"]})
            else:
                problems.append(_problem(promo, "Проверьте ручную привязку", list(options)))
            continue
        if not options and sku and (index[1].get(code) or by_model.get(_model(promo))):
            rejected = index[1].get(code) or by_model[_model(promo)]
            problems.append(
                _problem(
                    promo, "Не совпадает полный артикул", list({keys[id(r)] for r in rejected})
                )
            )
            continue
        if not options and len(designs[code]) > 1:
            problems.append(_problem(promo, "Один код акции у разных исполнений", []))
            continue
        if not options and _standalone(promo):
            key = "adl-promo-" + fingerprint(
                (sku, code, _model(promo), _unit(promo), _facts(promo))
            )
            products.setdefault(key, {"key": key, "base": None, "bases": [], "promos": []})
            products[key]["promos"].append(promo)
            continue
        selected, reason = _choose(options, promo, by_name)
        if selected:
            products[selected]["promos"].append(promo)
        else:
            problems.append(_problem(promo, reason, list(options)))
    return sorted(products.values(), key=lambda p: p["key"]), problems
