# app/infrastructure/sources/ridan/special_ic.py
"""Заголовки, варианты заказа, матрицы катушек и состав комплектов КИПиА."""

import re

from .special_common import Record, amount, clean, fact, parameter

_CODE = re.compile(r"(?=.*\d)[A-Z0-9-]{5,}\*?")


def _components(code: str, text: str, page: int, line: int, description: str) -> list[Record]:
    parts = re.findall(r"\b([A-Z0-9-]+)\s*[—–-]\s*(\d+)\s*шт", text)
    if not parts or len(parts) != text.count("шт"):
        raise ValueError(f"{code} — не распознан состав комплекта")
    return [
        {
            "from_code": code,
            "to_code": part,
            "quantity": int(qty),
            "unit": "шт",
            "kind": "component",
            "page": page,
            "row": line,
            "comment": description,
        }
        for part, qty in parts
    ]


def layout(matrix: list[list[str]], rub: bool) -> Record:
    """Базовая шапка определяет роль, дополнительные уровни — режим и среду."""
    top = matrix[0]
    prices = [i for i, t in enumerate(top) if "Цена" in t]
    labels = [i for i, t in enumerate(top) if t.startswith(("Артикул", "Код"))]
    if (
        not prices
        or not labels
        or any(("с НДС" if rub else "без НДС") not in top[p] for p in prices)
    ):
        raise ValueError("КИПиА — не найдены шапка, цена или НДС")
    first = next(
        (i for i, row in enumerate(matrix) if any(_CODE.fullmatch(row[k]) for k in labels)), None
    )
    if first is None or first > 3:
        raise ValueError("КИПиА — не найден код заказа")
    codes = [i for i in labels if any(_CODE.fullmatch(row[i]) for row in matrix[first:])]
    if len(prices) > 1 and (
        len(prices) != len(codes) or not all("поверк" in top[p] for p in prices)
    ):
        raise ValueError("КИПиА — неоднозначное соответствие цен и кодов")
    titles = [
        " / ".join(dict.fromkeys(t for t in col if t)) for col in zip(*matrix[:first], strict=True)
    ]
    return {
        "codes": codes,
        "prices": prices,
        "first": first,
        "titles": titles,
        "matrix": any("с катушкой" in top[k] for k in codes),
        "header": matrix[:first],
    }


def _group_params(text: str, common: list[str], source: str) -> list[Record]:
    params = []
    for label, pat, unit in (
        ("Нормальное положение", r"\b(нормально закрытый|нормально открытый|НЗ|НО)\b", None),
        ("Уплотнение", r"\b(NBR|EPDM|PTFE)\b", None),
        (
            "Исполнение",
            r"\b(канальный|комнатный|накладной|уличный|кабельный|без катушки|с катушкой и штекером)\b",
            None,
        ),
    ):
        for match in re.finditer(pat, text):
            params.append(fact(label, match[1], unit, source))
    for value in common:
        if m := re.search(r"для крепления на трубопровод DN ([\d–-]+) мм", value):
            params.append(fact("DN трубопровода для крепления", m[1], "мм", source))
        if m := re.search(r"\((\d+) шт\.\)", value):
            params.append(fact("Количество в комплекте", m[1], "шт", source))
        if value.startswith("G ") and " — G " in value:
            params.append(fact("Присоединительная резьба", value.rstrip("."), None, source))
        if value.startswith("Для всех типов "):
            params.append(fact("Применимость", value, None, source))
        if m := re.match(
            r"(Выходной сигнал|Класс защиты|Класс точности|Материал корпуса|Рабочая среда|Температура рабочей среды|Электрическое подключение|Присоединение):?\s+(.+)",
            value,
        ):
            params.append(fact(m[1], m[2].rstrip("."), None, source))
    return params


def _attrs(
    b: Record, row: list[str], k: int, source: str
) -> tuple[list[Record], str | None, str | None, str]:
    codes = b["codes"]
    upper = next((col for col in codes if col > k), b["prices"][0])
    features = []
    model = pack = None
    variant = ""
    if b["matrix"]:
        variant = b["header"][1][k]
        features.append(fact("Питание катушки", variant, None, source + " (шапка)"))
        if len(b["header"]) > 2 and "бар" in b["header"][2][k]:
            features.append(
                fact("Давление для катушки", b["header"][2][k], None, source + " (шапка)")
            )
    elif len(b["prices"]) > 1:
        variant = "с поверкой" if "с поверкой" in b["header"][0][k] else "без поверки"
        features.append(fact("Поверка", variant, None, source + " (шапка)"))
    for j, title in enumerate(b["titles"]):
        if (
            not title
            or not row[j]
            or j in codes
            or j in b["prices"]
            or title in ("Состав комплекта", "Описание", "Наименование", "Фото")
        ):
            continue
        if b["matrix"] and j >= codes[0]:
            if not k < j < upper:
                continue
            title = title.removeprefix(b["header"][0][j] + " / ")
        if title in ("Тип", "Тип катушки"):
            model = row[j]
        if title.startswith("Упаковка"):
            pack = row[j]
        if title == "Тип клапана" and "Тип катушки" in b["titles"]:
            title = "Совместимые клапаны"
        features.append(parameter(title, row[j], f"{source}, столбец {j + 1}"))
    return features, model, pack, variant


def ic_row(
    row: list[str],
    b: Record,
    k: int,
    page: int,
    line: int,
    raw: Record,
    rub: bool,
    group: str,
    common: list[str],
    footnote: str | None,
) -> tuple[Record, list[Record]]:
    code = row[k].rstrip("*")
    price_col = b["prices"][b["codes"].index(k)] if len(b["prices"]) > 1 else b["prices"][0]
    price = amount(row[price_col])
    if not price or not _CODE.fullmatch(code) or not group:
        raise ValueError(f"Стр. {page} — неполная строка КИПиА {code}")
    source = f"стр. {page}, строка {line}"
    params, model, pack, variant = _attrs(b, row, k, source)
    if "с поверкой" in group and not variant:
        params.append(fact("Поверка", "с поверкой", None, source + " (группа)"))
    if not model and not re.search(" для |[Кк]омплект|[Шш]текер", group):
        if series := re.search(r"\b[A-Z][A-Z-]*\d+[A-Z]*\b", group):
            model = series[0]
    if row[k].endswith("*"):
        raw["marker"] = "*"
        raw["footnote"] = footnote
        if footnote:
            params.append(fact("Примечание", footnote, None, source + " (сноска)"))
    links = []
    text = re.sub(r"^\d+(?:\.\d+)?\.\s*", "", group)
    original = text
    if "Состав комплекта" in b["titles"]:
        idx = b["titles"].index("Состав комплекта")
        original = row[idx + 1]
        links = _components(code, row[idx], page, line, original)
        params.extend(
            [
                fact("Состав комплекта", row[idx], None, source),
                fact("Описание комплекта", original, None, source),
            ]
        )
    else:
        text += " " + (model or "") if model and model not in text else ""
        if variant:
            text += f", {variant}"
        keys = (
            "Диапазон",
            "Длина",
            "Присоединение",
            "DN",
            "Выходной сигнал",
            "Питание",
            "Напряжение",
            "Функция",
        )
        attrs = [p for p in params if p["name"].startswith(keys) and p["value"] != variant]
        if attrs:
            text += ", " + ", ".join(f"{p['value']} {p['unit'] or ''}".strip() for p in attrs[:3])
    params.extend(_group_params(group, common, source + " (группа)"))
    raw.update(header=b["header"], code_column=k + 1, price_column=price_col + 1, common=common)
    item = {
        "page": page,
        "row": line,
        "name": clean(f"{text} {code}"),
        "original": original,
        "group": group,
        "code": code,
        "params": params,
        "model": model,
        "raw": raw,
        "pack": pack,
    }
    if rub:
        item.update(gross=price, rub=price, currency="RUB")
    else:
        item.update(net=price, currency="у.е.")
    return item, links
