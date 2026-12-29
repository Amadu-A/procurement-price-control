# app/domain/ldrf_identity.py
"""Подтверждённое исполнение ЛД. Эти признаки только запрещают сомнительное слияние."""

import re
from collections import defaultdict
from collections.abc import Iterator, Mapping
from decimal import Decimal

from app.domain.catalog import normalized
from app.domain.catalog_characteristics import ldrf_technical, raw_parameters
from app.domain.characteristics import decimal_text, dictionary
from app.domain.terms import area_for

_NUMBER = r"\d{1,6}(?:[.,]\d{1,5})?"
_END = r"(?!\w|[.,]\d|\s*[/×хx*–-]\s*\d)"
_BORE = rf"{_NUMBER}(?:\s*[/×хx]\s*{_NUMBER}){{0,2}}"
_DN = re.compile(rf"(?i)\b(?:ду|dn)\s*[:=–-]?\s*({_BORE})(?:\s*(мм|mm))?{_END}")
_PN = re.compile(rf"(?i)\b(?:ру|pn)\s*[:=–-]?\s*({_NUMBER})(?:\s*(мпа|mpa|бар|bar|кпа|kpa))?{_END}")
_STEEL = re.compile(
    r"(?i)\b(?:из\s+)?стал(?:ь|и)\s+(?!\d+\s*(?:мм|см|м)\b)(\d{1,2}(?:[а-яa-z]\d{0,2}){0,6})\b"
)
_CONTROL = re.compile(r"(?i)\bс\s+(редуктором|электроприводом|рукояткой|маховиком)\b")
_THREAD = re.compile(r"(?i)(?<![\w/])((?:ВР|НР)(?:\s*/\s*(?:ВР|НР)){1,2})(?![\w/])")
_VALVE = re.compile(
    r"(?i)(?<![\w./-])(?:LD[ .]+)?(47\.\d{3}\.\d+\.\d+\.M\d{2})(?:\s+(GAS|W/R))?(?![\w./-])"
)
_UNRESOLVED = re.compile(
    r"(?i)\b(?:ру|pn|ду|dn|kvs)\s*[:=–-]?\s*(?:[<>≤≥]|до\s+|от\s+)?\s*\d"
    r"|(?<!\w)[+-]?\d+(?:[.,]\d+)?\s*°[cс]\b"
)
_REFERENCE = re.compile(
    r"(?i)\b(?:для|под|совместим\w* с|в комплекте с)\s+"
    r"(?:[а-я]+\s+){0,2}(?:кран|клапан|затвор|задвижк|сч[её]тчик|труб|фланц|фланец)\w*\b[^,;]*$"
)
_RULES = (
    (_DN, "Условный проход"),
    (_PN, "Номинальное давление"),
    (_STEEL, "Марка стали"),
    (_CONTROL, "Тип управления"),
    (_THREAD, "Тип резьбы"),
)
_ROLE = {
    "Условный проход": "dn",
    "Диаметр условного прохода": "dn",
    "Диаметр условного прохода (DN)": "dn",
    "Первый условный проход": "dn",
    "Второй условный проход": "dn2",
    "Третий условный проход": "dn3",
    "Номинальное давление": "pn",
    "Рабочее давление": "working_pressure",
    "Максимальное рабочее давление": "max_pressure",
    "Марка стали": "steel",
    "Материал корпуса": "body",
    "Материал": "material",
    "Тип управления": "control",
    "Управление": "control",
    "Вид управления": "control",
    "Рабочая среда": "medium",
    "Тип продукта": "product_type",
    "Серия": "series",
    "Тип присоединения": "connection",
    "Присоединение": "connection",
    "Тип резьбы": "thread",
    "Бренд": "brand",
    "Газовый": "gas",
}
_CONTROLS = {
    "редуктором": "редуктор",
    "электроприводом": "электропривод",
    "рукояткой": "рукоятка",
    "маховиком": "маховик",
}
_ROLE_LABELS = {
    "предельное рабочее давление": "Максимальное рабочее давление",
    "давление рабочее": "Рабочее давление",
    "давление номинальное": "Номинальное давление",
    "условное давление": "Номинальное давление",
    "диаметр номинальный": "Условный проход",
    "номинальный диаметр, dn": "Условный проход",
    "диаметр условный": "Условный проход",
}


def technical_parameters(properties: list[dict]) -> list[dict]:
    """Компактная проекция для param. Исходный список остаётся у строки импорта."""
    return [
        p
        for p in properties
        if p.get("name") != "Среда"
        and ldrf_technical(str(p.get("name") or "").strip(), str(p.get("value") or ""))
    ]


def title_facts(title: str) -> Iterator[dict]:
    """Сохраняет исходную единицу Ру и обе части Ду вместе с дословной цитатой."""
    for pattern, label in _RULES:
        for match in pattern.finditer(title):
            if _REFERENCE.search(title[: match.start()]):
                continue
            value = match[1]
            if pattern is _CONTROL:
                value = _CONTROLS[value.casefold()]
            yield dict(
                name=label,
                value=value,
                unit=match[2] if match.lastindex == 2 else None,
                evidence=match[0],
                origin="rule",
            )


def needs_review(title: str) -> bool:
    """Диапазон, предел или неразобранная роль требуют проверки до присоединения."""
    rest = _PN.sub(" ", _DN.sub(" ", title))
    return bool(_UNRESOLVED.search(rest))


def supplied_values(structured: list, area: str) -> set[tuple[str, str]]:
    """Проверяем каждое поле API один раз, независимо от количества цитат."""
    return {pair for entry in structured for pair in _measurements(*entry, area)}


def supplied_fact(field: dict, supplied: set[tuple[str, str]], area: str) -> bool:
    """Различное написание одного измерения в API и заголовке не является спором."""
    actual = set(_measurements(field["name"], field["value"], field["unit"] or "", area))
    return bool(actual) and actual.issubset(supplied)


def _measurements(label: str, value: str, unit: str, area: str) -> Iterator[tuple[str, str]]:
    d = dictionary()
    name, v, u, issue = d.normalized(label, value, unit, area)
    if issue and (local := _ROLE_LABELS.get(normalized(label))) and not d.find(label, unit, area):
        name, v, u, issue = d.normalized(local, value, unit, area)
    role = _ROLE.get(name)
    if not role:
        return
    if role in {"dn", "dn2", "dn3", "pn"}:
        # Подпись и единица могут повторяться в самом значении. Нельзя брать его префикс.
        pattern, prefix = (_PN, "PN") if role == "pn" else (_DN, "DN")
        match = pattern.fullmatch(value) or pattern.fullmatch(prefix + value)
        if match:
            if unit and match[2] and d.unit(unit)[0] != d.unit(match[2])[0]:
                return
            value, unit = match[1], unit or match[2] or ""
        if role == "pn":
            symbol, kind, scale = d.unit(unit)
            if symbol == "кПа" and kind == "pressure" and re.fullmatch(_NUMBER, value):
                value = decimal_text(Decimal(value.replace(",", ".")) * scale / d.unit("МПа")[2])
                unit = "МПа"
            _, v, u, issue = d.normalized(name, value, unit, area)
        else:
            parts = re.split(r"[/×хx]", value, flags=re.I)
            roles = ("dn", "dn2", "dn3") if role == "dn" else (role,)
            if len(parts) <= len(roles) and re.fullmatch(_BORE, value, re.I):
                for key, part in zip(roles, parts, strict=False):
                    _, number, _, error = d.normalized("Условный проход", part, unit, area)
                    if not error:
                        yield key, number
            return
    if issue:
        return
    text = normalized(v)
    if role == "control":
        text = text.removeprefix("с ")
        text = _CONTROLS.get(text, text)
        if text == "ручное с редуктором":
            text = "редуктор"
    if role == "thread":
        styles = {"внутренняя": "вр", "наружная": "нр", "внешняя": "нр"}
        parts = [styles.get(s, s) for s in re.split(r"\s*/\s*", text)]
        text = parts[0] if len(set(parts)) == 1 else "/".join(parts)
    if role == "brand" and text in {"ld pride", "лд прайд", "лд", "ld прайд"}:
        text = "ld"
    if text:
        yield role, " ".join(filter(None, (text, normalized(u))))


def technical_identity(values: Mapping) -> dict[str, str]:
    """Словарь общий, признаки локальны для сравнения со строкой прямой поставки."""
    title = values.get("name") or ""
    area = area_for(title)
    found = defaultdict(set)
    identifiers = [str(values.get(k) or "") for k in ("article", "mpn", "model")]
    for field in raw_parameters({"param": values.get("param"), "ldrf": values.get("ldrf")}):
        if field[0].casefold() == "каталожное обозначение":
            identifiers.append(field[1])
            found["catalog_designation"].add(normalized(field[1]))
        for role, value in _measurements(*field, area):
            found[role].add(value)
    for part in [*identifiers, title]:
        for valve in _VALVE.finditer(part):
            found["valve"].add(normalized(valve[1] + " " + (valve[2] or "")))
    for fact in title_facts(title):
        for role, value in _measurements(fact["name"], fact["value"], fact["unit"] or "", area):
            found[role].add(value)
    result = {"_ldrf": "source" if values.get("ldrf") else "peer"}
    if values.get("ldrf_ambiguous_sku"):
        result["_ldrf_ambiguous_sku"] = "yes"
    conflicts = []
    for key, options in sorted(found.items()):
        # У тройника API перечисляет два типа резьбы, название — три конца по порядку.
        if key == "thread" and len(options) == 2:
            short, full = sorted(options, key=len)
            if (
                len(short.split("/")) == 2
                and len(full.split("/")) == 3
                and set(short.split("/")) == set(full.split("/")) == {"вр", "нр"}
            ):
                options = {full}
        if len(options) == 1:
            result["_ldrf_" + key] = next(iter(options))
        else:
            # Не заменяем повторный параметр последним и не выбираем между API и названием.
            conflicts.append(key)
    if conflicts:
        result["_ldrf_conflict"] = ",".join(conflicts)
    if values.get("ldrf") and needs_review(title):
        result["_ldrf_pending"] = "unresolved_parameters"
    return result


def ldrf_conflict(left: Mapping, right: Mapping) -> str | None:
    """Проверяет только известные одноимённые роли до общего решения по артикулу."""
    if "source" not in (left.get("_ldrf"), right.get("_ldrf")):
        return None
    if left.get("_ldrf_ambiguous_sku") or right.get("_ldrf_ambiguous_sku"):
        return "ldrf_ambiguous_sku"
    a, b = (row if row.get("_ldrf") else technical_identity(row) for row in (left, right))
    if role := a.get("_ldrf_conflict") or b.get("_ldrf_conflict"):
        return "ldrf_conflict_" + role
    if a.get("_ldrf_valve") != b.get("_ldrf_valve"):
        return "ldrf_valve_variant"
    if valve := a.get("_ldrf_valve"):
        # Короткий индекс у газового и водяного исполнения одинаков. Не считаем
        # неподтверждённое исполнение W/R вариантом крана без суффикса.
        for data, facts in ((left, a), (right, b)):
            medium = {"газ": "да", "вода": "нет"}.get(facts.get("_ldrf_medium"))
            signals = {facts.get("_ldrf_gas"), data.get("ld_medium"), medium}
            if any((v == "да") != valve.endswith(" gas") for v in signals if v in {"да", "нет"}):
                return "ldrf_valve_medium"
    for key in a:
        if key.startswith("_ldrf_") and b.get(key) and a[key] != b[key]:
            if key in {"_ldrf_body", "_ldrf_material"}:
                # Неуказанная марка латуни не противоречит явной. Две разные марки — конфликт.
                base, detailed = sorted((a[key], b[key]), key=len)
                if base == "латунь" and re.fullmatch(r"латунь л[а-я]*\d+(?:-\d+)*", detailed):
                    continue
            return key[1:]
    if a.get("_ldrf_pending") or b.get("_ldrf_pending"):
        return "ldrf_unresolved_parameters"
    return None
