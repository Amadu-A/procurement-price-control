# app/infrastructure/sources/ridan/cold_books.py
"""Системы управления, MCHE и справочники замен холодильных компонентов."""

import re
from collections import defaultdict
from decimal import Decimal

from .cold_base import Record, clean, document_date, fact, money
from .cold_sheet import Sheet


def _device_params(description: str, source: str) -> list[Record]:
    params = []
    patterns = (
        ("Количество реле", r"(\d+) реле", "шт"),
        ("Тип датчика", r"\b(NTC|Pt1000)\b", None),
        ("Сопротивление датчика", r"(\d+)\s*кОм", "кОм"),
        ("Длина кабеля", r"(\d+(?:[,.]\d+)?)\s*[мm]\b", "м"),
        ("Количество в упаковке", r"промпак по (\d+) шт", "шт"),
        ("Количество датчиков в комплекте", r"\+\s*(\d+)\s+датчик", "шт"),
        ("Количество датчиков в комплекте", r"датчик температуры \((\d+) шт", "шт"),
        ("Интерфейс", r"\b(Modbus)\b", None),
        ("Диапазон давления", r"(-?\d+\s*(?:\.\.\.|–|-)\s*\d+)\s*бар", "бар"),
        ("Выходной ток", r"(\d+\s*(?:\.\.\.|–|-)\s*\d+)\s*мА", "мА"),
        ("Выходное напряжение", r"(\d+(?:,\d+)?-\d+(?:,\d+)?) В", "В"),
    )
    for name, pattern, unit in patterns:
        if m := re.search(pattern, description, re.I):
            params.append(fact(name, m[1], source, unit))
    return params


def controls(s: Sheet, rows: list[Record], links: list[Record]) -> Record:
    if s.title.strip() == "Главная":
        return {"role": "Оглавление"}
    for col, name in zip("ABC", ["Код", "Тип", "Описание"], strict=True):
        s.header(col, 2, name)
    s.header("D", 3, "без НДС")
    s.header("E", 3, "с НДС")
    group = s.title
    main = []
    for n in s.rows():
        code = s.at("A", n)
        if n < 4 or not code:
            continue
        model, description = s.at("B", n), s.at("C", n)
        if not model and "аксессуары" in code.casefold():
            group = f"{s.title} / {code}"
            continue
        if not (model and description):
            raise ValueError(f"Нет типа или описания {s.source('A', n)}")
        source = s.source("C", n)
        params = _device_params(description, source)
        pack = next((x["value"] for x in params if x["name"] == "Количество в упаковке"), None)
        if model.replace(" ", "") == s.title.replace(" ", ""):
            main.append(code)
        else:
            for device in main:
                links.append(
                    dict(
                        kind="accessory",
                        from_code=device,
                        to_code=code,
                        sheet=s.title,
                        row=n,
                        comment=group,
                    )
                )
            if main:
                params.append(fact("Применимость", s.title, source))
        # Запятая может отделять сопротивление от длины внутри скобок или
        # десятичную часть числа. Тип ставим до всей группы параметров.
        stop = re.search(r",|\s+(?:\(|для\b|NTC\b|Pt1000\b|\d)", description, re.I)
        end = stop.start() if stop else len(description)
        rows.append(
            s.record(
                n,
                "A",
                "DE",
                model=model,
                group=group,
                original=description,
                name=f"{description[:end]} {model}{description[end:]}, {code}",
                params=params,
                pack=pack,
                raw=dict(currency=s.at("D", 1)),
            )
        )
    return {"role": "Электронные системы", "currency": s.at("D", 1), "header": "A2:E3"}


def mche(s: Sheet, rows: list[Record], links: list[Record]) -> Record:
    headers = [
        "Код",
        "Модель",
        "Применение",
        "Габариты",
        "Диаметр",
        "из наличия",
        "под заказ",
        "за 1 шт",
        "за упаковку",
        "за упаковку",
        "Статус",
        "Складская",
    ]
    for col, label in zip("ABCDEFGHIJKL", headers, strict=True):
        s.header(col, 8, label)
    s.header("I", 9, "без НДС")
    s.header("J", 9, "с НДС 22%")
    legend = next((s.at("A", n) for n in s.rows() if "мультипак" in s.at("A", n)), "")
    for n in s.rows():
        if n <= 9 or not s.at("B", n):
            continue
        model = s.at("B", n)
        dims = re.split(r"\s*[xх×]\s*", s.at("D", n), flags=re.I)
        if len(dims) != 3 or not all(re.fullmatch(r"\d+(?:[.,]\d+)?", d) for d in dims):
            raise ValueError(f"Изменилась схема размеров {s.source('D', n)}")
        params = [
            fact(name, value, s.source("D", n), "мм")
            for name, value in zip(("Длина", "Высота", "Глубина"), dims, strict=True)
        ]
        for col, name, unit in (
            ("C", "Применение", None),
            ("E", "Диаметр коллекторов", "мм"),
            ("F", "Минимальный заказ из наличия", "шт"),
            ("G", "Минимальный объём под заказ", "шт"),
        ):
            params.append(fact(name, s.at(col, n), s.source(col, n), unit))
        if (m := re.search(r"-(I|S)(?:-|$)", model)) and legend:
            if info := re.search(rf"\b{m[1]}\s*[—-]\s*(.+?)(?:\s+I\s*[—-]|$)", legend):
                params.append(fact("Тип упаковки", info[1], s.source("B", n)))
        row = s.record(
            n,
            "A",
            "IJ",
            group="Микроканальные воздушные теплообменники MCHE",
            model=model,
            name=f"{s.at('C', n)} Ридан {model}, {s.at('A', n)}",
            original=model,
            params=params,
            availability=s.at("K", n),
            min_stock=s.at("F", n),
            min_order=s.at("G", n),
            stock_program=s.at("L", n),
            raw=dict(piece=s.evidence("H", n), legend=legend, dimensions=s.at("D", n)),
        )
        piece = money(s.values[f"H{n}"].value)
        formula = clean(row["raw"]["prices"][0]["formula"]).replace("$", "").replace(" ", "")
        pack = None
        if formula in {f"=G{n}*H{n}", f"=H{n}*G{n}"} and piece and row["net"]:
            if abs(Decimal(piece) * Decimal(row["min_order"]) - Decimal(row["net"])) <= Decimal(
                "0.005"
            ):
                pack = row["min_order"]
        row.update(
            net=piece,
            gross=None,
            unit="шт",
            pack=pack,
            pack_net=row["net"],
            pack_gross=row["gross"],
        )
        if not pack:
            row["raw"]["warning"] = "Не подтверждено количество в расчёте цены упаковки"
        if not piece:
            row["status"] = "missing"
        rows.append(row)
    return dict(header="A8:L9", date=document_date(s.at("A", 6)), legend=legend)


def cross_reference(s: Sheet, links: list[Record], key: str) -> Record:
    s.header("B", 1, "Код Danfoss")
    s.header("C", 1, "Код Ридан")
    detailed = key == "cross_pl40"
    s.header("E" if detailed else "D", 1, "отличие")
    for n in s.rows():
        if n == 1 or not (old := s.at("B", n)):
            continue
        replacement = s.at("C", n)
        new = None if replacement in {"", "-", "—", "–"} else replacement
        links.append(
            dict(
                kind="replacement",
                from_code=old,
                to_code=new,
                from_name=s.at("A", n),
                to_name=s.at("D", n) if detailed else None,
                comment=s.at("E" if detailed else "D", n),
                sheet=s.title,
                row=n,
                raw_code=replacement,
            )
        )
    return {"role": "Справочник замен", "header": "A1:E1" if detailed else "A1:D1"}


def unique_links(links: list[Record], report: Record) -> list[Record]:
    index = {}
    options = defaultdict(set)
    for link in links:
        old, new = link["from_code"], link["to_code"]
        if new:
            options[old].add(new)
        key = old, new, link["comment"].casefold()
        item = index.setdefault(key, {**link, "occurrences": []})
        item["occurrences"].append(
            {k: link[k] for k in ("sheet", "row", "from_name", "to_name", "raw_code")}
        )
    report["links"] = dict(
        input=len(links),
        distinct=len(index),
        unmatched=sum(not x["to_code"] for x in links),
        pairs=sum(map(len, options.values())),
        multiple=sum(len(v) > 1 for v in options.values()),
    )
    return list(index.values())
