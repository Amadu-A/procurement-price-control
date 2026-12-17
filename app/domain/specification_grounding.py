# app/domain/specification_grounding.py
"""Проверка цитат в спецификации без требования второй грамматики для каждого свойства."""

import re
from collections import defaultdict
from functools import cache

from app.domain.characteristics import dictionary, key
from app.domain.specification_measurements import NUMBER, OP, operator

SOURCES = {"name": "Caption", "article": "Article", "brand": "Brand", "note": "Note"}
# Только целые смысловые сочетания. Пересечение наборов слов не доказывает тождество.
GENERAL = {
    "толщина рамы": "Рама",
    "ширина рамы": "Рама",
    "высота рамы": "Рама",
    "толщина стенки рамы": "Рама",
    "толщина листа стали": "Толщина стали",
    "монтажная высота цоколя": "Высота цоколя",
    "высота корпуса шкафа": "Высота корпуса",
    "ширина корпуса шкафа": "Ширина корпуса",
    "глубина корпуса шкафа": "Глубина корпуса",
}
MEASURE_PREFIX = re.compile(rf"({OP})(?:{NUMBER}×)*$", re.I)
LIMIT = re.compile(rf"^({OP})\s*(?=\d)", re.I)


def vocabulary(definitions: dict) -> tuple[dict, dict]:
    names, aliases = defaultdict(set), defaultdict(set)
    for name, spec in definitions.items():
        names[key(name)].add(name)
        for alias in spec.get("aliases", ()):
            aliases[key(alias)].add(name)
    return dict(names), dict(aliases)


@cache
def current_vocabulary() -> tuple[dict, dict]:
    return vocabulary(dictionary().definitions)


def resolve(label: str, index: tuple[dict, dict] | None = None) -> tuple[str, str]:
    names, aliases = index or current_vocabulary()
    normalized = key(label)
    for fields, how in ((names, "canonical"), (aliases, "alias")):
        options = fields.get(normalized)
        if options:
            if len(options) == 1:
                return next(iter(options)), how
            return label, "ambiguous"
    parent = GENERAL.get(normalized)
    if parent and names.get(key(parent)) == {parent}:
        return parent, "general"
    return label, "original"


def source_field(row: dict, fragment: str, label: str = "") -> str | None:
    preferred = {
        "Артикул": "article",
        "Бренд": "brand",
        "Организация из спецификации": "brand",
    }.get(label)
    if preferred and fragment in (row.get(preferred) or ""):
        return preferred
    return next((k for k in SOURCES if fragment in (row.get(k) or "")), None)


def valid_shape(item: object) -> bool:
    return (
        isinstance(item, dict)
        and set(item) == {"name", "value", "unit", "evidence"}
        and all(isinstance(item[k], str) and item[k].strip() for k in ("name", "value", "evidence"))
        and (item["unit"] is None or isinstance(item["unit"], str))
    )


def literal(text: str) -> str:
    text = re.sub(r"(?<=\d),(?=\d)", ".", key(text)).replace("–", "-").replace("—", "-")
    text = re.sub(r"(?<=\d)\s*[хx×*]\s*(?=\d)", "×", text)
    return re.sub(r"\s+", "", text).replace("≥", ">=").replace("≤", "<=")


AXIS_ORDER = re.compile(r"[вшгд](?:\s*[xх×*]\s*[вшгд]){2}", re.I)
AXIS_NAMES = {"высота": "в", "ширина": "ш", "глубина": "г", "длина": "д"}


def axes_confirmed(label: str, token: str, quote: str, line: str) -> bool:
    """Без подписи размерного ряда известен порядок чисел, но не названия осей."""
    order = AXIS_ORDER.search(line)
    letters = re.findall("[вшгд]", key(order[0])) if order else []
    if declared := AXIS_ORDER.search(label):
        return letters == re.findall("[вшгд]", key(declared[0]))
    axis = AXIS_NAMES.get(key(label))
    if not axis or not token[0].isdigit():
        return True
    dimensions = re.search(rf"{NUMBER}×{NUMBER}×{NUMBER}", literal(quote))
    if not dimensions:
        return True
    return axis in letters and dimensions[0].split("×")[letters.index(axis)] == token


def unit_confirmed(token: str, unit: str, quote: str) -> bool:
    """Пробел после единицы отделяет следующее слово, в том числе в «230 В AC»."""
    for match in re.finditer(re.escape(unit) + r"(?![а-яa-z²³\d])", quote, re.I):
        preceding = literal(quote[: match.start()])
        if re.search(re.escape(token) + rf"(?:×{NUMBER}){{0,2}}$", preceding):
            return True
    return False


def grounded(row: dict, proposals: list) -> tuple[list, list]:
    """Значение и единица должны быть частью одной цитаты, включая границы чисел."""
    facts, errors = [], []
    for item in proposals:
        if not valid_shape(item):
            errors.append(
                dict(proposal=item, reason="Неверная структура свойства", category="structure")
            )
            continue
        label = item["name"].strip()
        name, resolution = resolve(label)
        value, unit, quote = item["value"].strip(), (item["unit"] or "").strip(), item["evidence"]
        field = source_field(row, quote, name)
        if unit and value.endswith(unit) and value[: -len(unit)].strip():
            value = value[: -len(unit)].strip()
        limit = LIMIT.match(value)
        prefix = limit[1] if limit else ""
        if prefix:
            value = value[limit.end() :]
        # Контекст самой цитаты не позволяет выдать «2» из «12» или «1,2» за значение.
        line = row[field] if field else ""
        position = line.find(quote)
        sample = literal(quote)
        token = literal(value)
        at = sample.find(token)
        match = bool(field and token and at >= 0)
        if field and token == "да" and not unit:
            match = bool(
                re.search(r"(?<!\w)" + re.escape(label) + r"(?!\w)", quote, re.I)
                and not re.search(r"\b(?:не|без|нет)\b", quote, re.I)
            )
        if match and any(c.isdigit() for c in token):
            left = literal(line[:position])[-2:] + sample[:at]
            right = sample[at + len(token) :] + literal(line[position + len(quote) :])[:2]
            if token[0].isdigit() and re.search(r"\d[.]?$", left):
                match = False
            if token[-1].isdigit() and re.match(r"[.]?\d", right):
                match = False
        if unit and not unit_confirmed(token, unit, quote):
            match = False
        if match and not axes_confirmed(label, token, quote, line):
            match = False
        if "гост" in key(label) and "гост" not in key(quote):
            match = False
        if name in {"Стандарт", "ГОСТ"} and not re.search(
            r"ГОСТ|DIN|ISO|EN\b|ОСТ\b|ТУ\b", quote, re.I
        ):
            match = False
        if (
            name in {"Производитель", "Бренд", "Страна", "Страна производства"}
            and field != "brand"
            and not re.search(r"бренд|производител|изготовител|страна", quote, re.I)
        ):
            match = False
        if not match:
            errors.append(
                dict(
                    proposal=item,
                    reason="Цитата не подтверждает значение или единицу",
                    category="ungrounded",
                )
            )
            continue
        op = "="
        if token[0].isdigit():
            # Общий знак габаритов относится ко всем осям. Знак из другого параметра не переносим.
            before = sample[:at]
            context = MEASURE_PREFIX.search(before)
            if at == 0 and not before and field:
                prior = re.search(rf"({OP})\s*$", line[:position], re.I)
                if prior and prior[1]:
                    quote = line[prior.start() : position + len(quote)]
                    context = prior
            op = operator(context[1] if context else "")
            if op == "=":
                op = {"неменее": ">=", "неболее": "<="}.get(before[-7:], op)
            if prefix and operator(prefix) != op:
                errors.append(
                    dict(proposal=item, reason="В цитате другой оператор", category="ungrounded")
                )
                continue
            if re.fullmatch(rf"{NUMBER}(?:-|…|\.\.+){NUMBER}", token):
                op = "about_range" if op == "~" else "range"
        if (
            name in {"Степень защиты", "Класс защиты"}
            and value.isdigit()
            and "ip" in sample
            and not unit
        ):
            value = "IP" + value
        facts.append(
            dict(
                name=name,
                original_name=label,
                resolution=resolution,
                value=value,
                unit=unit or None,
                operator=op,
                evidence=quote,
                source=SOURCES[field],
                origin="vlm",
            )
        )
    return facts, errors
