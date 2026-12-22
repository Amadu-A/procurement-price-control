# app/domain/specification_facts.py
"""Локальные признаки наименования и чтение результатов старых версий."""

import re

from app.domain.specification_evidence import validate_row

# Менять при изменении правил проверки цитат и автоматического разбора наименования.
FACTS_VERSION = 4

# Текстовые обозначения, которых нет в закрытом словаре технического подбора.
_DIMENSION = re.compile(
    r"(?<![\w.,-])(\d+(?:[.,]\d+)?(?:\s*[xх×]\s*\d+(?:[.,]\d+)?){1,2})(?:\s*(мм|см|м)\b|(?=\s|[,;)]|$))",
    re.I,
)
_PREFIX = re.compile(
    r"^(вводно[-‑ ]распределительное устройство|распределительный шкаф управления|щит АВР|частотный преобразователь|ящик с однофазным разделительным трансформатором|плавкая вставка|переключатель одноклавишный настенный|лоток оцинкованный (?:не)?перфорированный|крышка для лотка|кабель|провод|болт|гайка|шайба|ящик силовой|коробка ответвительная|клеммная колодка|переключатель кулачковый|светильник|лампа накаливания|пиктограмма|хомут гибкий|крышка|угол|ответвитель)\b",
    re.I,
)
_UNITS = {
    "а": "А",
    "в": "В",
    "вт": "Вт",
    "квт": "кВт",
    "гц": "Гц",
    "мм": "мм",
    "см": "см",
    "м": "м",
    "кг": "кг",
    "бар": "бар",
}
_LABELS = {"а": "Ток", "в": "Напряжение", "вт": "Мощность", "квт": "Мощность", "гц": "Частота"}
_EXPLICIT = re.compile(
    r"\b(бренд|изготовитель|производитель|страна(?: производства)?|материал|артикул|модель|обозначение|тип изделия)\s*[:=]\s*([^,;\n]+)",
    re.I,
)


def normalized(value: str) -> str:
    return (
        re.sub(r"\s+", "", value.casefold())
        .replace("×", "х")
        .replace("x", "х")
        .replace(",", ".")
        .replace("ё", "е")
    )


def literal_facts(name: str, *, allow_article: bool = True) -> list[dict]:
    """Текстовые признаки, дополняющие технические грамматики."""
    facts = {}

    def add(label, value, unit, evidence):
        if not evidence or evidence not in name:
            return
        if label == "Тип изделия" and any(n == "Тип изделия" for n, _, _ in facts):
            return
        key = (label, normalized(value), normalized(unit or ""))
        facts.setdefault(key, dict(name=label, value=value, unit=unit, evidence=evidence))

    if m := _PREFIX.search(name):
        add("Тип изделия", m[0], None, m[0])
    cable = re.match(r"^(?:кабель|провод|шнур)\b", name, re.I)
    dimensions = [] if cable else list(_DIMENSION.finditer(name))
    for m in dimensions:
        add(
            "Размеры",
            " × ".join(re.split(r"\s*[xх×]\s*", m[1], flags=re.I)),
            m[2].lower() if m[2] else None,
            m[0],
        )
    for m in re.finditer(r"\b(\d{1,3})\s*(?:°(?![СC])|градус(?:ов|а)?\b)", name, re.I):
        if re.search(r"\bугол\b", name, re.I):
            add("Угол", m[1], "°", m[0])
    for m in re.finditer(
        r"\b([A-Z]|DN|Ду)\s*=\s*(\d+(?:[.,]\d+)?(?:\s*[-–]\s*\d+(?:[.,]\d+)?)?)\s*(мм|см|м)\b",
        name,
        re.I,
    ):
        add(m[1], m[2], m[3].lower(), m[0])
    for m in re.finditer(r"(?<!\w)(\d+\s*\*\s*\d+(?:\s*[-*]\s*\d+)?)\s*(мм|см|м)\b", name, re.I):
        if not cable:
            add("Размеры", re.sub(r"\s*\*\s*", " × ", m[1]), m[2].lower(), m[0])
    for m in re.finditer(r"\bразмер(?:ом)?\s+(\d+(?:[–-]\d+)?(?:\s*\(\d+[-–]\d+\))?)", name, re.I):
        add("Размер", m[1], None, m[0])
    for m in re.finditer(r"\bIP\s*([0-6X][0-9X][A-Z]?)\b", name, re.I):
        add("Степень защиты", "IP" + m[1].upper(), None, m[0])
    for m in re.finditer(r"\b(?:ВРУ|РШУ\d*|ЩАВР)[-‑][А-ЯЁA-Z\d-]+\b", name):
        add("Обозначение", m[0], None, m[0])
    for m in re.finditer(r"\bв соответствии со схемой\b", name, re.I):
        add("Требование", m[0][:1].upper() + m[0][1:], None, m[0])
    for m in _EXPLICIT.finditer(name):
        if not allow_article and m[1].casefold() == "артикул":
            continue
        add(m[1].capitalize(), m[2].strip(), None, m[0])
    for m in re.finditer(r"(?<![\w.,])(\d+(?:[.,]\d+)?)\s*(кВт|Вт|Гц|А|В)\b", name, re.I):
        # Строчную «в» или «а» после пробела можно спутать с предлогом или союзом.
        if m[2] in {"в", "а"} and m.start(2) != m.end(1):
            continue
        k = m[2].lower()
        add(_LABELS[k], m[1], _UNITS[k], m[0])

    return list(facts.values())


def caption_facts(name: str, proposals: list) -> list[dict]:
    """Совместимость со старыми файлами, где не сохранялись условия поиска."""
    facts = {
        (x["name"], normalized(x["value"]), normalized(x["unit"] or "")): x
        for x in literal_facts(name)
    }

    def add(label, value, unit, evidence):
        if label == "Тип изделия" and any(n == label for n, _, _ in facts):
            return
        facts.setdefault(
            (label, normalized(value), normalized(unit or "")),
            dict(name=label, value=value, unit=unit, evidence=evidence),
        )

    cable = re.match(r"^(?:кабель|провод|шнур)\b", name, re.I)
    dimensions = [] if cable else list(_DIMENSION.finditer(name))
    valid = []
    for f in proposals[:80]:
        if not isinstance(f, dict) or not all(
            isinstance(f.get(k), str) and f[k].strip() for k in ("name", "value", "evidence")
        ):
            continue
        ev = f["evidence"]
        if ev not in name or (f.get("unit") is not None and not isinstance(f["unit"], str)):
            continue
        if f["name"] in (
            "Изготовитель",
            "Производитель",
            "Бренд",
            "Страна",
            "Страна производства",
            "Назначение",
        ):
            continue
        if f["name"] == "Размеры" and not f.get("unit") and not cable:
            if (
                re.fullmatch(r"\d{2,4}/\d{2,4}", f["value"])
                and re.search(r"(?<![\w/])" + re.escape(f["value"]) + r"(?![\w/])", ev)
                and re.search(r"\b(?:угол|лоток|крышка|ответвитель)\b", name, re.I)
            ):
                add("Размеры", f["value"], None, ev)
            continue
        if f["name"] == "Надпись" and not f.get("unit"):
            if ev == "«" + f["value"] + "»" and re.search(
                r"\b(?:плакат\w*|знак\w*|надпись)\b", name, re.I
            ):
                add("Надпись", f["value"], None, ev)
            continue
        if f["name"] == "Обозначение" and not f.get("unit"):
            code = f["value"].strip()
            if (
                re.fullmatch(r"[A-ZА-ЯЁ]{1,8}[- ]?\d[\w.,/\-]*", code)
                and not re.match(r"(?:IP|DIN|ГОСТ|DN|PN|Д[Уу]|Р[Уу]|М\d|M\d)", code)
                and re.search(r"(?<!\w)" + re.escape(code) + r"(?!\w)", ev)
                and not any(normalized(code) == value for _, value, _ in facts)
            ):
                add("Обозначение", code, None, ev)
            continue
        if f["name"] in ("Тип изделия", "Вид изделия"):
            if (
                not f.get("unit")
                and sorted(f["value"].casefold().split()) == sorted(ev.casefold().split())
                and name.startswith(ev)
                and re.fullmatch(r"[а-яёА-ЯЁ-]+(?: [а-яёА-ЯЁ-]+){0,5}", ev)
                and not re.search(r"россия|неизвестн|без названия|нет данных", ev, re.I)
                and (len(name) == len(ev) or not name[len(ev)].isalnum())
            ):
                add("Тип изделия", ev, None, ev)
            continue
        valid.append(f)
    verified, _ = validate_row({"name": name}, valid)
    for f in verified:
        label, ev = f["name"], f["evidence"]
        if f.get("origin") == "designation" or label in (
            "Бренд",
            "Изготовитель",
            "Производитель",
            "Страна",
            "Назначение",
        ):
            continue
        if label in ("Сечение жилы кабеля", "Количество жил", "Марка кабеля") and (
            any(ev in m[0] for m in dimensions)
            or not re.search(r"(?<!\d)" + re.escape(ev) + r"(?!\d)", name)
        ):
            continue
        if label in ("Напряжение", "Ток") and re.search(r"\d\s+[ва]\b", ev):
            continue
        if label == "Тип изделия":
            if name.startswith(ev):
                add(label, ev, None, ev)
            continue
        if label in ("Модель", "Марка", "Обозначение") and (
            normalized(f["value"]) not in normalized(ev)
            or re.fullmatch(r"ip\d+|россия", normalized(f["value"]))
            or any(normalized(f["value"]) in normalized(m[0]) for m in dimensions)
        ):
            continue
        if any(
            normalized(f["value"]) == v and (normalized(f.get("unit") or "") == u)
            for _, v, u in facts
        ):
            continue
        add(label, f["value"], f.get("unit"), ev)
    return list(facts.values())
