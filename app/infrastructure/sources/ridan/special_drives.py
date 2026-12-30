# app/infrastructure/sources/ridan/special_drives.py
"""Собственные редакции насосов и преобразователей. Цены не пересчитываются."""

import re
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from .special_common import Record, amount, clean, fact, parameter, result
from .special_xlsx import Sheet, worksheets


def _group(text: str, source: str) -> list[Record]:
    params = []
    for title, pattern, unit in (
        ("Степень защиты", r"\b(IP[X\d]+)", None),
        ("Панель управления", r"([^;]+панель[^;]+)", None),
        ("Перегрузочная способность", r"перегрузка (\d+%)", None),
        ("Рабочая температура", r"рабочая температура ([^°]+)°", "°C"),
        ("Диапазон температур жидкости", r"температур жидкости ([^°]+)°", "°C"),
        ("Максимальная длина моторного кабеля", r"длина моторного кабеля до (\d+)", "м"),
        ("Класс изоляции", r"Класс изоляции (\w+)", None),
        ("Класс энергоэффективности", r"Класс энергоэффективности (\w+)", None),
        ("Номинальное давление", r"PN (\d+) бар", "бар"),
        ("Напряжение питания", r"Напряжение питания ([^,]+) В", "В"),
        ("Частота питания", r"(\d+) Гц", "Гц"),
        ("Материалы", r"([^;]*(?:чугун|стали)[^;]*)", None),
    ):
        if match := re.search(pattern, text, re.I):
            param = fact(title, match[1].strip(), unit, source)
            if " до " in match[0]:
                param["operator"] = "до"
            params.append(param)
    return params


def _details(title: str, value: str, source: str) -> list[Record]:
    title = title.replace("пере- грузки", "перегрузки").replace("Торм ключ", "Тормозной ключ")
    if title == "В×Ш×Г, мм":
        dims = re.split(r"\s*[xх×]\s*", value, flags=re.I)
        if len(dims) != 3 or not all(amount(d) for d in dims):
            raise ValueError(f"{source} — В×Ш×Г")
        return [
            fact(name, amount(x), "мм", source)
            for name, x in zip(("Высота", "Ширина", "Глубина"), dims, strict=True)
        ]
    if supply := re.fullmatch(r"Вход (.+), выход (.+)", value, re.I):
        return [
            fact("Входное напряжение", supply[1], "В", source),
            fact("Выходное напряжение", supply[2], "В", source),
        ]
    if supply := re.fullmatch(r"(.+) В, (\d+) Гц", value):
        return [
            fact("Напряжение питания", supply[1], "В", source),
            fact("Частота питания", supply[2], "Гц", source),
        ]
    title = title.replace("Мощность Р", "Мощность P").replace("Ду,мм", "DN, мм")
    if title.startswith("Мощность P1") and "/" in value:
        return [
            fact(f"Мощность P1 на скорости {i}", x, "Вт", source)
            for i, x in enumerate(value.split("/"), 1)
        ]
    if title == "Частота вращения":
        return [fact(title, value, "об/мин", source)]
    params = [parameter(title, value, source)]
    if m := re.search(r"\bDN(\d+)", value):
        params.append(fact("DN", m[1], "мм", source))
    return params


def _overload(params: list[Record], raw: Record) -> None:
    values = {p["name"]: p for p in params}
    if not (declared := values.get("Перегрузочная способность")):
        return
    rated = amount(values.get("Номинальный выходной ток", {}).get("value"))
    over = amount(values.get("Ток перегрузки", {}).get("value"))
    if rated and over:
        ratio = Decimal(over) / Decimal(rated)
        if abs(ratio - Decimal(declared["value"].rstrip("%")) / 100) > Decimal(".05"):
            raw["review"] = (
                f"Перегрузка в группе {declared['value']}, отношение токов {ratio}. Уточнить режим."
            )
            declared.update(review=True, comparable=False)


def _table(s: Sheet, rf: bool) -> tuple[list[Record], Record]:
    h = next((i for i, v in s.rows.items() if v.get("A") == "Кодовый номер"), 0)
    header = s.rows.get(h, {})

    def find(p: str) -> str:
        for col, t in header.items():
            if p in t.lower():
                return col
        raise ValueError(f"{s.title} — не найден столбец {p}")

    net, gross, discount, stock = (
        find("без ндс"),
        find("с ндс"),
        find("группа скидок"),
        find("наличие"),
    )
    group = s.rows.get(h + 1, {}).get("A", "")
    if not group or "у.е." not in header[net] or (h + 1, gross) not in s.merges:
        raise ValueError(f"{s.title} — неизвестная шапка")
    facts = _group(group, f"{s.title}!A{h + 1}")
    legend = {}
    for v in s.rows.values():
        if m := re.match(r"(\d+)\s*[–-]\s*(.+)", v.get("C", "")):
            legend[m[1]] = m[2].rstrip(";.")
    rows = []
    for i, values in s.rows.items():
        if i <= h + 1 or not values.get("A"):
            continue
        model = values.get("B")
        if not model or (status := values.get(stock)) not in legend:
            raise ValueError(f"{s.title}!A{i} — нет модели или неизвестная доступность")
        params = [dict(p) for p in facts]
        for col, title in header.items():
            value, addr = s.lookup(i, col)
            if value and "B" < col < discount:
                params.extend(_details(title, value, f"{s.title}!{addr}"))
        raw = s.provenance(i, "A", net, gross)
        raw.update(header=header, availability_code=status, description=group)
        if rf:
            _overload(params, raw)
        net_value, gross_value = amount(values.get(net)), amount(values.get(gross))
        rows.append(
            {
                "code": values["A"],
                "model": model,
                "group": group,
                "original": model,
                "name": clean(f"{group if rf else group.split(';')[0]} {model}"),
                "params": params,
                "sheet": s.title,
                "row": i,
                "cell": f"A{i}",
                "discount": values.get(discount),
                "net": net_value,
                "gross": gross_value,
                "currency": "у.е.",
                "status": "numeric" if net_value and gross_value else "missing",
                "availability": f"{status} — {legend[status]}",
                "raw": raw,
                "hidden": s.hidden or i in s.hidden_rows,
            }
        )
    if not rows:
        raise ValueError(f"{s.title} — нет товарных строк")
    return rows, {
        "sheet": s.title,
        "header_row": h,
        "header": header,
        "group": group,
        "legend": legend,
        "rows": len(rows),
        "price_cols": net + gross,
    }


def drives(path: Path, rf: bool) -> Record:
    tables, rows = [], []
    models = defaultdict(set)
    for s in worksheets(path):
        if s.title == "НДС":
            tables.append(
                {
                    "sheet": s.title,
                    "hidden": s.hidden,
                    "coefficient": s.lookup(1, "A")[0],
                    "purpose": "служебный лист, пересчёт не применяется",
                }
            )
            continue
        subset, t = _table(s, rf)
        tables.append(t)
        rows.extend(subset)
        for row in subset:
            models[row["code"]].add(row["model"])
    for row in rows:
        if len(models[row["code"]]) > 1:
            row["variant"] = row["model"]
            row["raw"]["review"] = (
                "Код соответствует нескольким моделям, требуется сверка по исполнению"
            )
    return result(
        "XLSX, объединённый заголовок и колонки от кодового номера до наличия",
        rows,
        [],
        tables,
        sheets=[t["sheet"] for t in tables],
    )
