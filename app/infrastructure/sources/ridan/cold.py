# app/infrastructure/sources/ridan/cold.py
"""Документы холодильной техники Ридан. Одно вхождение — одна строка до сведения тарифов."""

import re
from collections import Counter
from pathlib import Path

from openpyxl import load_workbook

from .cold_base import Record, document_date
from .cold_books import controls, cross_reference, mche, unique_links
from .cold_bphe import bphe
from .cold_industrial import industrial, references
from .cold_pdf import compressors
from .cold_sheet import Sheet

_BOOKS = {"controls": controls, "mche": mche, "bphe": bphe}
_CROSS = {"cross_pl01", "cross_pl40"}
_PROFILES = {
    "controls": "PL25R. A — артикул, B — тип, C — описание, D/E — у.е. без/с НДС. "
    "Датчики и аксессуары привязаны к контроллеру по листу. Без самостоятельной ставки НДС.",
    "scroll": "По сетке модели и следующей за ней полосе упаковки. Колонки типа, патрубков, "
    "режима, объёма, масла, массы, упаковки, кода заказа, количества и цен. "
    "У принадлежностей код слева, собственное описание и применимость. Цены не делятся на фасовку.",
    "piston_r": "По полосе кода справа перед ценами. Режимы производительности и единицы "
    "по собственной шапке каждой таблицы. У принадлежностей код слева.",
    "industrial_cold": "PL40R. Видимая пара между группой скидок и складом. Проверка ссылок ВПР "
    "по коду слева в каждом блоке. Описание или тип справа от кода. Состав без новой цены.",
    "bphe": "B — артикул, C — тип, E/F — у.е. без/с НДС, G–N — стороны и патрубки, O/P — "
    "статус и программа. У комплекта F — описание, O/P — цены. Условия по префиксу кода и типу.",
    "mche": "A — артикул, B — модель, C — назначение, D — L×H×D, E — диаметр, F/G — минимумы, "
    "H — штука без НДС, I/J — упаковка без/с НДС, K/L — наличие и программа. Курс не задан.",
    "cross_pl01": "A/B Danfoss → C Ридан. D — отличия. Прочерк сохраняется без связи.",
    "cross_pl40": "A/B Danfoss → C/D Ридан. E — отличия. Сведение по концам связи и комментарию.",
}


def _book(key: str, path: Path) -> Record:
    values = load_workbook(path, data_only=True, keep_links=False)
    formulas = load_workbook(path, data_only=False, keep_links=False)
    rows = []
    links = []
    sheets = []
    report = {"sheets": sheets}
    issued = None
    if key in {"controls", "bphe"} and not re.fullmatch(r"[a-fA-F0-9]{64}", path.stem):
        issued = document_date(path.name)
    if key == "industrial_cold":
        index = references(Sheet(values["ИСХОДНИК"], formulas["ИСХОДНИК"]))
    for ws in values:
        s = Sheet(ws, formulas[ws.title])
        start = len(rows)
        old = len(links)
        if key in _CROSS:
            item = cross_reference(s, links, key)
        elif key == "industrial_cold":
            item = industrial(s, rows, index)
        else:
            item = _BOOKS[key](s, rows, links)
        if item.get("date"):
            issued = item["date"]
        item.update(
            sheet=s.title,
            state=ws.sheet_state,
            filter=ws.auto_filter.ref,
            rows=len(rows) - start,
            links=len(links) - old,
        )
        if not (
            item["rows"]
            or item["links"]
            or item.get("role")
            in {"Оглавление", "Справочный лист", "Справочник размеров и присоединений"}
        ):
            raise ValueError(f"{s.title}: нет товарных строк")
        sheets.append(item)
    if key == "industrial_cold":
        report["reference"] = dict(
            rows=sum(map(len, index.values())),
            codes=len(index),
            repeats={k: v for k, v in index.items() if len(v) > 1},
            unused=sorted(set(index) - {r["code"] for r in rows}),
        )
    if key in _CROSS:
        links = unique_links(links, report)
    if key == "bphe":
        active = {x["code"] for x in rows if not x["hidden"]}
        report["cross_presence"] = {
            k: len({x[k] for x in links} & active) for k in ("from_code", "to_code")
        }
        report["hidden"] = dict(
            Counter(
                "sheets" if r["raw"]["hidden_sheet"] else ("positive" if r["net"] else "no_price")
                for r in rows
                if r["hidden"]
            )
        )
    return dict(rows=rows, links=links, date=issued, report=report)


def parse(key: str, path: Path) -> Record:
    """Разобрать оригинал. Файлы контрольных выборок в обработке не участвуют."""
    result = compressors(path) if key in {"scroll", "piston_r"} else _book(key, path)
    rows = result["rows"]
    if not rows and not (key in _CROSS and result["links"]):
        raise ValueError(f"{key}: нет данных для публикации")
    counts = Counter(r["code"] for r in rows)
    sample = rows or result["links"]
    examples = []
    for i in sorted({0, len(sample) // 2, len(sample) - 1}):
        fields = (
            "sheet",
            "row",
            "page",
            "cell",
            "code",
            "name",
            "net",
            "gross",
            "pack_net",
            "pack_gross",
            "from_code",
            "to_code",
            "status",
        )
        examples.append({k: sample[i][k] for k in fields if k in sample[i]})
    result["report"].update(
        layout=_PROFILES[key],
        examples=examples,
        date=result["date"],
        date_source={
            "scroll": "Обложка",
            "piston_r": "Обложка",
            "mche": "MCHE!A6",
            "bphe": "Подсказка имени книги",
            "controls": "Подсказка имени книги",
        }.get(key),
        rows=len(rows),
        codes=len(counts),
        status=dict(Counter(r["status"] for r in rows)),
        repeats={k: v for k, v in counts.items() if v > 1},
        method="Координаты таблиц и глифов PDF"
        if "pages" in result["report"]
        else "Шапки, формулы и кеш XLSX",
    )
    return result
