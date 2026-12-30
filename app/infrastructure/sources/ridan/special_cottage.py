# app/infrastructure/sources/ridan/special_cottage.py
"""BIFF коттеджной автоматики. Таблица переходов не участвует в идентификации."""

import re
from pathlib import Path

import xlrd

from .special_common import Record, amount, clean, fact, result


def _attributes(name: str, where: str) -> tuple[str | None, list[Record]]:
    text, _, note = name.partition("Внимание!")
    model = re.search(
        r"\b(?:[A-Z][A-Za-z\d]*-[A-Za-z0-9]+(?: set| MN| KA(?: UK)?| M30[RS]| RA)?|"
        r"LV KA|SmartHeat(?: Gateway)?|WD|RT\d+RF \+ RX\d+)\b",
        text,
    )
    params = []
    for title, pattern, unit in (
        ("Условный проход", r"(?:Ду|DN)\s*(\d+)", "мм"),
        ("Количество контуров", r"(\d+) контур", None),
        ("Количество в комплекте", r"\((\d+) шт\.\)", "шт"),
        (
            "Материал",
            r"(латуни никелированной|латунь никелированная|латунь|нержавеющей стали)",
            None,
        ),
        ("Покрытие", r"(никелированный)", None),
        ("Количество приводов", r"(?<!\S)(\d+) привод", None),
        ("Количество каналов", r"(\d+) канал", None),
        ("Количество скоростей", r"(\d+)(?:-х | )скорост", None),
        ("Напряжение питания", r"(\d+)\s*[VВ]\b", "В"),
        ("Нормальное положение", r"((?:NO|NC) норм\. \w+)", None),
        ("Монтаж", r"(встраиваемый|накладной)", None),
        ("Цвет", r"(белый|черный)", None),
        ("Беспроводное подключение", r"(Wi-Fi)", None),
        ("Присоединение", r"(М\d+х\d+[.,]\d+|RA/RTR|G[\d/]+['“”]*\s*(?:вн)?|\d/\dx\d/\d)", None),
        ("Номинальное давление", r"PN(\d+)", None),
        ("Максимальная температура", r"Tmax (\d+)", "°C"),
        ("Размер", r"(\d+х\d+\.\d+)", None),
        ("Длина", r"(\d+)\s*метр", "м"),
        ("Монтажный размер", r"(\d+)\s*мм", "мм"),
        ("Исполнение", r"(осевой, угловой|угловой|прямой|без насоса)", None),
        (
            "Состав",
            r" с ((?:кронштейнами|расходомерами|термометрами|(?:ручным|автоматическим) воздухоотводчиком).*?)(?:, \d+ контур|, латунь| Временно|$)",
            None,
        ),
        ("Насос в составе", r"насосом (.+)", None),
        ("Материал труб", r"\((PEX, [^)]+)\)", None),
    ):
        if match := re.search(pattern, text):
            params.append(fact(title, match[1].strip(), unit, where))
    if note:
        params.append(fact("Примечание", note.strip(), None, where))
    return model[0] if model else None, params


def _links(sheet: xlrd.sheet.Sheet) -> list[Record]:
    direct = None
    links = []
    for i in range(sheet.nrows):
        old, title, new, description, note = map(clean, sheet.row_values(i, 0, 5))
        if old.startswith("Прямые замены"):
            direct = True
        elif "непрямые" in old.lower():
            direct = False
        elif old and title and not old.startswith("Код "):
            if direct is None or (direct and not new):
                raise ValueError(f"{sheet.name}!A{i + 1} — неясная замена")
            links.append(
                {
                    "sheet": sheet.name,
                    "row": i + 1,
                    "from_code": old,
                    "from_name": title,
                    "to_code": new or None,
                    "to_name": description,
                    "kind": "direct" if direct else "alternative",
                    "comment": note or description,
                }
            )
    if not links:
        raise ValueError("Отсутствуют строки замен Данфосс-Ридан")
    return links


def cottage(path: Path) -> Record:
    book = xlrd.open_workbook(filename=str(path), formatting_info=True)
    sheet = book.sheet_by_name("Прайс-лист")
    other = book.sheet_by_name("Таблица замен Данфосс-Ридан")
    links = _links(other)
    header = next((i for i in range(sheet.nrows) if sheet.cell_value(i, 1) == "Код"), None)
    if header is None or not all(
        v in clean(sheet.cell_value(header, col))
        for col, v in enumerate(
            ("Наименование", "Группа скидок", "без НДС у.е.", "с НДС у.е.", "с НДС руб"), 2
        )
    ):
        raise ValueError("Коттеджная автоматика — не распознана шапка цен")
    factor, condition, rate = map(clean, sheet.row_values(0, 4, 7))
    rows = []
    for i in range(header + 1, sheet.nrows):
        code, name, discount = map(clean, sheet.row_values(i, 1, 4))
        if not code and not name:
            continue
        if not code or not name:
            raise ValueError(f"{sheet.name}!B{i + 1} — неполная строка")
        prices = sheet.row_slice(i, 4, 7)
        cells = {}
        for col, cell in zip("EFG", prices, strict=True):
            fmt = book.format_map[book.xf_list[cell.xf_index].format_key].format_str
            cells[col] = {"value": str(cell.value), "format": fmt, "type": cell.ctype}
            if cell.ctype == xlrd.XL_CELL_ERROR:
                cells[col]["error"] = xlrd.error_text_from_code.get(cell.value, "Ошибка Excel")
        net, gross, rub = (
            amount(cell.value) if cell.ctype == xlrd.XL_CELL_NUMBER else None for cell in prices
        )
        model, params = _attributes(name, f"{sheet.name}!C{i + 1}")
        raw = {
            "cells": cells,
            "factor_E1": factor,
            "rate_condition": condition,
            "rate_G1": rate,
            "source": "G — прямая сумма RUB с НДС, E/F — у.е. без/с НДС",
        }
        item = {
            "sheet": sheet.name,
            "row": i + 1,
            "cell": f"B{i + 1}",
            "code": code,
            "original": name,
            "name": name,
            "model": model,
            "group": "Коттеджная автоматика",
            "discount": discount,
            "params": params,
            "net": net,
            "gross": gross,
            "rub": rub,
            "currency": "у.е.",
            "raw": raw,
            "hidden": bool(sheet.rowinfo_map.get(i) and sheet.rowinfo_map[i].hidden),
        }
        if "временно не поставляется" in name.lower():
            item.update(status="blocked", availability="Временно не поставляется")
            raw["reason"] = "Временно не поставляется"
        elif not all((net, gross, rub)):
            item["status"] = "missing"
            raw["reason"] = "Нет достоверной суммы в колонках E/F/G"
        rows.append(item)
    return result(
        "BIFF, раздельные цены E/F/G и типы ошибок Excel",
        rows,
        links,
        [
            {
                "sheet": sheet.name,
                "header_row": header + 1,
                "header": sheet.row_values(header, 1, 7),
                "rows": len(rows),
                "price_cols": "EFG",
                "code_col": "B",
                "rate": condition,
                "value": rate,
            },
            {"sheet": other.name, "links": len(links), "header": other.row_values(2, 0, 5)},
        ],
        sheets=book.sheet_names(),
    )
