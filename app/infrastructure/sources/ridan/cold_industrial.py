# app/infrastructure/sources/ridan/cold_industrial.py
"""PL40R. Независимые области цен, состав комплектов и сверка по таблице ВПР."""

import re
from collections import defaultdict
from decimal import Decimal

from openpyxl.utils import get_column_letter as col

from .cold_base import Record, fact, money
from .cold_sheet import Sheet

_STOCK = {"●": "Достаточное наличие", "◑": "Ограниченное наличие", "○": "Под заказ"}
_KEY = re.compile(r"\d[A-ZА-Я0-9+.-]+", re.I)


def references(s: Sheet) -> dict[str, list[Record]]:
    s.header("M", 1, "без НДС")
    s.header("N", 1, "с НДС")
    index = defaultdict(list)
    for n in s.rows():
        code = s.at("A", n)
        if n > 1 and code:
            index[code].append(dict(row=n, values={c: s.at(c, n) for c in "ABCDEFGHIJKLMNOPQ"}))
    return dict(index)


def _validate(s: Sheet, row: Record, index: dict[str, list[Record]]) -> None:
    code = row["code"]
    raw = row["raw"]
    refs = index.get(code, [])
    raw["reference_rows"] = [r["row"] for r in refs]
    if len(refs) > 1:
        differing = [c for c in "CEFGHIJK" if len({r["values"][c] for r in refs}) > 1]
        if differing:
            row["name"] = f"{row['group'].split(' / ')[-1]} {row['original']}, {code}"
            raw.update(
                references=refs,
                disputed_columns=differing,
                review=[
                    "У одинаковых ключей ВПР расходятся технические условия. Сверить исполнение."
                ],
            )
            row["params"] = [
                p
                for p in row["params"]
                if not any(
                    p["name"].startswith(k)
                    for k in ("МРД", "Рабочая температура", "Рабочая среда", "Присоединение")
                )
            ]
    for i, cell in enumerate(raw["prices"]):
        formula = (cell["formula"] or "").replace("$", "").upper()
        if not formula:
            continue
        key = f"{raw['code_column']}{row['row']}"
        expected = rf"=VLOOKUP\({key},'?ИСХОДНИК'?!A:[N-Z],{13 + i},FALSE\(\)\)"
        if not re.fullmatch(expected, formula) or not refs:
            raise ValueError(f"{s.title}!{cell['cell']}: изменилась формула или ссылка ВПР")
        choices = {money(r["values"]["MN"[i]]) for r in refs}
        if (
            len(choices) != 1
            or None in choices
            or not money(cell["value"])
            or abs(Decimal(money(cell["value"])) - Decimal(next(iter(choices)))) > Decimal("0.005")
        ):
            raw["warning"] = f"Результат {s.title}!{cell['cell']} расходится с ИСХОДНИК"
            row["status"] = "conflict"


def _pricing_columns(s: Sheet, n: int, start: int) -> int:
    """У тарифной пары рядом находятся скидка слева и локальная легенда склада справа."""
    for i in range(start + 2, min(start + 20, 28)):
        if s.at(col(i), n).startswith("Группа скидок"):
            s.header(col(i + 1), n, "без НДС")
            s.header(col(i + 2), n, "с НДС")
            s.header(col(i + 3), n, "Склад")
            if any(
                d.hidden and (d.min or 0) <= i + 2 and (d.max or 0) >= i + 1
                for d in s.values.column_dimensions.values()
            ):
                raise ValueError(f"Изменилась видимость цен {s.source(col(i), n)}")
            return i
        if s.at(col(i), n) == "Кодовый номер":
            break
    return 0


def _description(s: Sheet, n: int, header: int, start: int, end: int, raw: Record) -> list[Record]:
    fields = []
    for i in range(start + 1, end):
        k = col(i)
        value = s.at(k, n, True)
        if not value or value in {"--", "-", "#N/A"} or s.coordinate(k, n, True) != f"{k}{n}":
            continue
        label = s.at(k, header, True)
        if "Цена" in label:
            raw.setdefault("excluded", []).append(s.evidence(k, n))
            continue
        if label == "Тип" and i == start + 1:
            continue
        if label == "Тип":
            label = "Исполнение"
        if label == "Присоединение" and s.at(k, header + 1) in ("Вход", "Выход"):
            label += f", {s.at(k, header + 1)}"
        if label.startswith("Пропускная способность с фильтрующей сеткой"):
            # В этой редакции четыре скрытых значения без указания размера сетки.
            raw.setdefault("unlabelled", {})[k] = value
            continue
        if label in ("Описание", "Позиция на рис.", "Позиция на чертеже", "Поз. на рис."):
            raw.setdefault("drawing", {})[k] = value
            continue
        if not label:
            raw.setdefault("unlabelled", {})[k] = value
            continue
        name, comma, unit = label.partition(", ")
        unit = unit if comma else None
        if unit in ("Вход", "Выход"):
            name, unit = label, None
        if unit == "B":
            unit = "В"
        if unit and value.endswith(f" {unit}"):
            value = value.removesuffix(f" {unit}")
        if name == "DN":
            name = "Условный проход"
        if name.startswith("МРД") and "/" in value:
            note = next((s.at("B", r) for r in s.rows() if "R717 (аммиак)" in s.at("B", r)), "")
            if note:
                fields.append(fact("Условия применения МРД", note, s.source(k, n)))
        fields.append(fact(name, value, s.source(k, n), unit))
    return fields


def _components(s: Sheet, n: int, code: str) -> list[Record]:
    components = []
    if s.title == "ЗИП":
        for r in range(n, s.values.max_row + 1):
            if s.coordinate("B", r, True) != f"B{n}":
                break
            components.append(
                dict(
                    row=r,
                    name=s.at("C", r),
                    material=s.at("D", r),
                    quantity=s.at("E", r),
                    position=s.at("F", r),
                    compatibility=s.at("H", r, True),
                )
            )
    elif s.title in ("SNV", "DSV"):
        for r in range(n + 1, s.values.max_row + 1):
            if s.at("B", r, True) == code and s.at("C", r):
                components.append(
                    dict(row=r, name=s.at("C", r), quantity=s.at("G", r), position=s.at("F", r))
                )
    elif s.title in ("ICLX-R", "PMLX") and s.at("C", n).startswith(s.title):
        start = next((r for r in s.rows() if s.at("B", r) == "Комплектация"), 0)
        if start:
            for r in range(start + 1, s.values.max_row + 1):
                if not s.at("G", r):
                    break
                components.append(dict(row=r, name=s.at("B", r), quantity=s.at("G", r)))
    return components


def _product(
    s: Sheet, n: int, header: int, start: int, end: int, group: str, section: str, currency: str
) -> Record:
    code = s.at(col(start), n)
    label = s.at(col(start + 1), header)
    original = s.at(col(start + 1), n)
    stock = s.at(col(end + 3), n)
    raw = dict(
        header=s.source(col(start), header),
        stock=stock,
        currency=currency,
        availability=s.evidence(col(end + 3), n),
        discount=s.evidence(col(end), n),
    )
    params = _description(s, n, header, start, end, raw)
    name = section or group
    if label == "Описание" and s.title != "ЗИП":
        name = original
    elif original:
        name += f" {original}"
    if components := _components(s, n, code):
        raw["components"] = components
        for item in components:
            text = ", ".join(
                item[k] for k in ("name", "material", "quantity", "compatibility") if item.get(k)
            )
            params.append(
                fact(
                    "Комплектация",
                    text,
                    s.source("B" if s.title in ("PMLX", "ICLX-R") else "C", item["row"]),
                )
            )
    details = [
        f"{p['name']} {p['value']} {p['unit'] or ''}".strip()
        for p in params
        if p["name"]
        in (
            "Условный проход",
            "Присоединение",
            "Рабочая температура",
            "Уставка срабатывания",
            "Напряжение",
            "Исполнение",
            "Типоразмер DN",
            "Размер фильтрующей сетки",
            "Тип вставки",
        )
    ]
    discount = s.at(col(end), n)
    if m := re.search(r"VLOOKUP\((\w+),", raw["discount"]["formula"] or ""):
        if m[1] != f"{col(start)}{n}":
            raw["review"] = ["Группа скидок ссылается на другую таблицу"]
            discount = None
    return s.record(
        n,
        col(start),
        col(end + 1) + col(end + 2),
        model=original if label == "Тип" else None,
        name=", ".join([name, code, *details]),
        original=original,
        group=" / ".join(dict.fromkeys(x for x in (group, section) if x)),
        params=params,
        discount=discount,
        availability=_STOCK.get(stock),
        raw=raw,
    )


def industrial(s: Sheet, rows: list[Record], index: dict[str, list[Record]]) -> Record:
    if s.title.strip() in {"Содержание", "Быстрый поиск по коду", "ИСХОДНИК"}:
        return {"role": "Справочный лист"}
    tables = []
    currency = next(
        (s.at(k, r) for r in range(1, 13) for k in "HIJKLMNOPQRX" if "Евро ЦБ" in s.at(k, r)), ""
    )
    for start in (2, 14, 20):
        key = col(start)
        group = s.at(key, 2, True) or s.at("B", 2, True)
        header = end = 0
        section = ""
        for n in s.rows():
            value = s.at(key, n)
            if value == "Кодовый номер":
                header = n
                end = _pricing_columns(s, n, start)
                if end:
                    tables.append(
                        dict(
                            header=s.source(key, n),
                            prices=col(end + 1) + col(end + 2),
                            discount=col(end),
                            stock=col(end + 3),
                        )
                    )
                continue
            if value.startswith("Комплектация"):
                end = 0
                continue
            if not _KEY.fullmatch(value):
                if n > 6 and start == 2 and value and len(value) < 100 and not s.at("C", n):
                    if value.startswith("Заглушка") or "поставляются" in value:
                        continue
                    if not any(s.at(k, n) for k in "DEFGH") and not (
                        s.title == "SFV-R" and not header
                    ):
                        section = value
                continue
            if not (header and end) or (not s.at(col(end + 1), n) and not s.at(col(end + 2), n)):
                continue
            row = _product(s, n, header, start, end, group, section, currency)
            _validate(s, row, index)
            rows.append(row)
    if not tables:
        raise ValueError(f"Нет ценовых таблиц {s.title}")
    return dict(tables=tables, currency=currency)
