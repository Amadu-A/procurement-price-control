# app/infrastructure/sources/cnp/retail.py
"""Оборудование CNP. Один комплект исходных документов, одна серия предложений."""

import re
from collections import Counter
from collections.abc import Iterator
from datetime import date
from decimal import InvalidOperation
from hashlib import sha256
from pathlib import Path
from zipfile import BadZipFile

import pymupdf
import pypdfium2 as pdfium
from lxml import etree
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.cnp.retail_documents import Sheet, Table, documents, key, require
from app.infrastructure.sources.cnp.retail_facts import describe, technical
from app.infrastructure.sources.cnp.retail_tables import (
    ABSENT,
    REQUEST,
    Layout,
    compare,
    individual,
    layouts,
    price_number,
    printed,
    verify_context,
)


def _engine_options(sheet: Sheet, table: Table, report: dict) -> None:
    """Отдельная матрица надбавок. Печатный пример не входит в товарные таблицы."""
    sizes = {}
    info = report["sections"][sheet.name.strip()]
    require(
        len(sheet.rows) == len(table) + 1
        and any("Пример расчета" in a.get(1, "") for a in sheet.rows.values()),
        "Изменились условия опций двигателей",
    )
    cells = printed(
        Sheet(
            sheet.name,
            {n: a for n, a in sheet.rows.items() if "Пример расчета" not in a.get(1, "")},
            sheet.origin,
        ),
        table,
    )
    for n, a in sheet.rows.items():
        name = a.get(1, "")
        if not name and len(a) > 1 and all(v.isdigit() for v in a.values()):
            sizes = a
        elif sizes and name and name != "Опция" and not name.startswith("Дополнительные"):
            by_size = {}
            for c, size in sizes.items():
                origin = sheet.origin.get((n, c), (n, c))
                if origin in cells and origin[1] >= min(sizes):
                    by_size[size] = cells[origin][1]
            require(by_size and (n, 1) in cells, f"Не распознана опция двигателя {n}")
            page = cells[n, 1][0]
            report["options"].append(
                dict(
                    sheet=sheet.name,
                    page=page,
                    row=n,
                    name=name,
                    by_size=by_size,
                    scope="YE2, YE3, YVF2",
                )
            )
            stats = report["pages"][str(page)]
            stats["type"] = "опции"
            stats["options"] += 1
        elif "Пример расчета" in name:
            report["excluded"].append(
                dict(
                    sheet=sheet.name,
                    row=n,
                    page=info["start"],
                    reason="Пример расчёта, не товар",
                    source=name,
                )
            )
            report["pages"][str(info["start"])]["excluded"] += 1
    info["type"] = "опции"


def _version(sheet: Sheet, layout: Layout, context: dict) -> str:
    family = sheet.name.strip()
    if family == "SJ":
        return ", ".join(filter(None, [layout.version, context.get(layout.article)]))
    if family == "SM":
        return context.get(1, "")
    if family == "SP" and context.get(1):
        return f"{context[1]}, {layout.version}"
    if family == "Двигатели" and not layout.model:
        return sheet.value(layout.head - 1, 1)
    if family == "QY":
        return sheet.value(layout.head - 1, layout.model)
    if family == "TD":
        return re.sub(
            r"Максимальное\s*рабочее\s*давление\s*(\d+)\s*бар",
            r"Максимальное рабочее давление \1 бар",
            layout.version,
        )
    return layout.version


def _product(
    sheet: Sheet,
    n: int,
    layout: Layout,
    pdf: dict,
    meta: dict,
    context: dict,
    report: dict,
    limits: dict,
    quote: dict,
) -> dict:
    item = individual(sheet, n, layout, pdf, report)
    section = sheet.name.strip()
    version = _version(sheet, layout, context)
    if section == "WQ" and "AC" in version and "EF" in item["article"]:
        # В одном издании несколько продолжающихся блоков EF напечатаны под шапкой AC.
        # Учитываем только подтверждённое схемой исполнение и комплектность пары.
        code = item["article"]
        require(
            meta.get("legend_checked")
            and "EF" in item["model"]
            and (("+ELB" in code and "+" in version) or ("+" not in code and "без АТМ" in version)),
            f"Неоднозначное исполнение WQ!{n}",
        )
        item["printed_version"] = version
        version = (
            "Исполнение с коленом под фланец - (EF + артикул аксессуара)"
            if "+" in code
            else "Исполнение под колено под фланец - (EF)"
        )
        report.setdefault("warnings", []).append(
            dict(
                sheet=sheet.name,
                row=n,
                page=item["page"],
                article=code,
                reason="Шапка AC, подтверждено EF по схеме и обозначению",
                original=item["printed_version"],
            )
        )
    if section == "TD" and re.match(r"TD(?:300|350)-.*\(I\)", item["model"]):
        note = next(
            (x for x in meta["technical"] if "TD(I)300 и TD(I)350" in x and "давление PN10" in x),
            None,
        )
        if note:
            version = "Максимальное рабочее давление PN10 по примечанию"
    accessory = section == "Двигатели" and not item["model"]
    article = item["article"]
    model = item["model"]
    if article in ABSENT:
        article = item["article"] = ""
    title, params, evidence, conditions = describe(sheet, n, layout, item, meta, version)
    price = quote["price"]
    label = layout.labels.get(layout.price, "")
    unit = "м" if "за 1 м" in label else "шт" if "/шт" in label else None
    if accessory:
        limits = {}
    if section == "Принадлежности для насосов WQ" and unit == "м":
        conditions.extend(
            row[1] for row in sheet.rows.values() if "Кабель отдельно от насоса" in row.get(1, "")
        )
    terms = dict(
        table=layout.head,
        cnp=True,
        section=meta["title"],
        page=item["page"],
        sheet=sheet.name,
        cell=quote["cell"],
        conditions=conditions,
        limits=limits,
        stock_program_mark=item["stock_program_mark"],
    )
    brand = (
        "Aikon"
        if "Aikon" in meta["title"] or (section == "Двигатели" and model) or section == "PD X"
        else "CNP"
    )
    values = dict(
        name=title,
        article=article or None,
        brand=brand,
        model=model.rstrip("*") or None,
        listed_price=price,
        retail_price=price,
        currency="USD",
        vat_mode="included",
        price_flags={"listed_price": quote["status"]},
    )
    if unit:
        values.update(unit=unit, price_unit=unit, price_quantity="1")
    identity = [
        section if section != "Принадлежности для насосов" else "Принадлежности для насосов SJ",
        article or model or item["description"],
    ]
    if not article and model:
        identity.append(version)
    stable = "cnp_retail_rf_by:" + sha256("\n".join(key(v) for v in identity).encode()).hexdigest()
    raw = dict(
        cnp=True,
        unit=unit,
        param=params,
        source_terms=terms,
        param_sources=evidence,
        series_limits=meta["limits"] if not accessory else [],
        quote=quote,
        designation=item,
        header=layout.head,
        columns={str(k): v for k, v in layout.labels.items()},
        original={str(k): v for k, v in sheet.rows[n].items()},
    )
    return dict(
        sheet=f"{section} · {get_column_letter(layout.price)}",
        row=n,
        source_key=stable,
        primary=True,
        values=values,
        raw=raw,
    )


def _merge(existing: dict, new: dict) -> None:
    raw = new["raw"]
    first = existing["raw"]
    p = existing["values"]
    q = new["values"]
    require(
        all(p[k] == q[k] for k in ("article", "model", "listed_price", "price_flags", "brand")),
        f"Конфликт вариантов {new['sheet']}!{new['row']}",
    )
    if not existing["sheet"].startswith("Принадлежности для насосов"):
        require(
            first["designation"]["power"] == raw["designation"]["power"],
            f"Разные мощности {new['sheet']}!{new['row']}",
        )
    else:
        for fact in raw["param"]:
            if fact["name"] in ("Применяемость", "Старое обозначение"):
                other = next((x for x in first["param"] if x["name"] == fact["name"]), None)
                if other and fact["value"] not in other["value"].split(" / "):
                    other["value"] += " / " + fact["value"]
                    first["param_sources"][fact["name"]] += ", " + str(new["row"])
    first.setdefault("repeats", []).append(dict(quote=raw["quote"], original=raw["original"]))


def _parse_sheet(sheet: Sheet, table: Table, report: dict) -> Iterator[dict]:
    name = sheet.name.strip()
    meta = report["sections"][name]
    if name == "Опции на НВ ЭД":
        _engine_options(sheet, table, report)
        return
    pdf = printed(sheet, table)
    groups = []
    items = {}
    context = {}
    counts = Counter()
    cms = {}
    packages = {}
    motor = None
    for (n, row), line in zip(sheet.rows.items(), table, strict=True):
        page = line[0][0]
        stats = report["pages"][str(page)]
        if found := re.search(
            r"^(\d+)(?:-х|-ти|-ми)?\s+полюс\w*.*?(\d{3,4})\s*об/мин", row.get(1, "")
        ):
            motor = (n, found[1], found[2])
        if headers := list(layouts(sheet, n)):
            verify_context(sheet, n - 1 if groups else 1, n, pdf, report)
            if not groups:
                limits = technical(meta, sheet.rows, n)
            groups = headers
            context = {}
            continue
        if not groups:
            continue
        if name == "SP" and row.get(1) == "Насосная часть":
            context = row
            continue
        if name == "SJ" and any("дюймовый электродвигатель" in v for v in row.values()):
            context = row
            continue
        if name == "SM" and re.fullmatch(r"[13]\s*[xх×]\s*\d+ В", row.get(1, "")):
            context = row
            continue
        has_model = False
        for layout in groups:
            val = sheet.value(n, layout.price)
            codecol = layout.article or layout.model or layout.name
            code = sheet.value(n, codecol)
            if code.lower() in ABSENT and layout.name:
                code = sheet.value(n, layout.name)
            if code.lower() in ABSENT:
                require(
                    price_number(val) is None and val.lower() not in REQUEST,
                    f"Цена без подтверждённого исполнения {name}!{n}",
                )
                if "отсутствует" in code.lower() or code.startswith("---"):
                    report["excluded"].append(
                        dict(
                            sheet=name,
                            row=n,
                            column=codecol,
                            page=page,
                            reason="Исполнение отсутствует",
                            source=row.get(1),
                        )
                    )
                    stats["excluded"] += 1
                continue
            if price_number(val) is None and val.lower() not in REQUEST:
                if (
                    not re.fullmatch(r"(?=.*[A-Za-zА-Яа-я])(?=.*\d)\S+", sheet.value(n, codecol))
                    or len(row) == 1
                ):
                    continue
                require(val in ("", "-"), f"Не распознана цена {name}!{n}")
                quote = dict(
                    sheet=sheet.name,
                    row=n,
                    cell=f"{get_column_letter(layout.price)}{n}",
                    page=page,
                    pdf=val,
                    xlsx=val,
                    status="empty",
                    price=None,
                )
            else:
                quote = compare(sheet, n, layout, pdf, report)
            if name == "Двигатели" and code.lower().startswith("в комплекте:"):
                parent = packages.get(quote["cell"])
                require(parent, f"Нет основного изделия для комплектации {n}")
                parent["raw"]["source_terms"]["conditions"].append(code)
                parent["raw"].setdefault("contents", []).append(dict(row=n, text=code))
                report["excluded"].append(
                    dict(
                        sheet=name,
                        row=n,
                        page=page,
                        reason="Состав комплекта, общая ячейка " + quote["cell"],
                        source=code,
                    )
                )
                stats["excluded"] += 1
                continue
            if name == "ЩУН" and (
                row.get(1, "").lower().startswith("опция") or layout.labels.get(1) == "Опция"
            ):
                scope = next(
                    (
                        sheet.value(j, 1)
                        for j in range(n - 1, 0, -1)
                        if re.match("^(Дополнительные опции|ОПЦИИ)", sheet.value(j, 1))
                    ),
                    "",
                )
                report["options"].append({**quote, "name": row.get(1), "scope": scope})
                stats["options"] += 1
                if stats["type"] == "описание":
                    stats["type"] = "опции"
                continue
            if name.startswith("CMS") and sheet.origin.get((n, codecol), (n, codecol))[0] < n:
                previous = items[cms[code]]
                previous["raw"]["source_terms"]["conditions"].append(
                    "Обновлённый двигатель — " + row[4] + " Вт"
                )
                previous["raw"]["alternate_power"] = dict(row=n, raw=row[4])
                continue
            product = _product(sheet, n, layout, pdf, meta, context, report, limits, quote)
            pk = product["source_key"]
            if name == "Двигатели":
                packages[quote["cell"]] = product
            if name.startswith("CMS"):
                cms[code] = pk
            if motor and name != "SP":
                pairs = [
                    ("Количество полюсов", motor[1], None),
                    ("Частота вращения", motor[2], "об/мин"),
                ]
                raw = product["raw"]
                if name.startswith("NISO") and motor[1] == "4" and motor[2] == "2900":
                    message = "В оригинале у четырёхполюсного двигателя 2900 об/мин при 50 Гц. Обороты требуют подтверждения."
                    raw["source_terms"]["conditions"].append(message)
                    report.setdefault("warnings", []).append(
                        dict(
                            sheet=name,
                            row=n,
                            page=page,
                            article=product["values"]["article"],
                            reason=message,
                            original=sheet.value(motor[0], 1),
                        )
                    )
                    pairs = pairs[:1]
                for label, v, unit in pairs:
                    if label not in raw["param_sources"]:
                        raw["param"].append(dict(name=label, value=v, unit=unit))
                        raw["param_sources"][label] = f"{sheet.name}!{motor[0]}"
            stats["type"] = "товары"
            stats["variants"] += 1
            stats[quote["status"]] = stats.get(quote["status"], 0) + 1
            if not has_model:
                stats["models"] += 1
                has_model = True
            if pk in items:
                _merge(items[pk], product)
                stats["duplicates"] += 1
                continue
            items[pk] = product
            counts[quote["status"]] += 1
    require(items, f"Не разобран ценовой раздел {name}")
    meta.update(offers=len(items), **counts)
    yield from items.values()


def parse(pdf: Path, xlsx: Path | None, effective: date, report: dict) -> Iterator[dict]:
    """Проверяет целую пару до выдачи первой строки. Временные файлы не создаёт."""
    try:
        sheets, tables = documents(pdf, xlsx, effective, report)
        report["options"] = []
        rows = [
            row
            for section, sheet in sheets.items()
            for row in _parse_sheet(sheet, tables[section], report)
        ]
    except SourceFormatError:
        raise
    except (
        OSError,
        ValueError,
        BadZipFile,
        InvalidFileException,
        InvalidOperation,
        KeyError,
        IndexError,
        pymupdf.FileDataError,
        pdfium.PdfiumError,
        etree.LxmlError,
    ) as error:
        raise SourceFormatError("CNP · повреждены документы или изменился формат таблиц") from error
    require(
        len(rows) == len({r["source_key"] for r in rows}),
        "Неоднозначная идентичность между листами",
    )
    require(len(rows) == len({(r["sheet"], r["row"]) for r in rows}), "Повтор адреса обработки")
    report["counts"] = dict(Counter(r["values"]["price_flags"]["listed_price"] for r in rows))
    report["offers"] = len(rows)
    report["coverage"] = dict(Counter(p["name"] for r in rows for p in r["raw"]["param"]))
    report["xlsx_only_prices"] = [
        row for row in report["differences"] if re.fullmatch(r"#{3,}", row["pdf"])
    ]
    yield from rows
