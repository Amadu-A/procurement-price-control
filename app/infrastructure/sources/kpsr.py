# app/infrastructure/sources/kpsr.py
"""Закупочные комплектации по скрытому листу «Расчёт» и индивидуальным условиям источника."""

import re
from collections import Counter
from dataclasses import replace
from decimal import Decimal

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.domain.catalog import fingerprint
from app.domain.characteristics import decimal_text
from app.domain.kpsr import (
    KV,
    LIMIT,
    MAKER,
    MODEL,
    TEMP,
    characteristic,
    drive_facts,
    valve_facts,
)
from app.infrastructure.sources.generic import GenericParser, product_row
from app.infrastructure.sources.kpsr_matrix import LAYOUT, Matrices
from app.infrastructure.sources.matrix_book import cents, decimal, finish, flat, grids

HEADER = [
    "Тип прайса",
    "Вид",
    "Серия",
    "ДУ",
    "Привод",
    "Запорность",
    "Материал корпуса",
    "Разгрузка",
    "РПЛ RUB",
    "№",
    "Маркировка",
]
BASE = "Базовая цена без НДС"


def records(grid, checkpoint):
    if [grid.text(1, k) for k in "BCDEFGHIJKL"] != HEADER:
        raise SourceFormatError("Проверьте заголовки B:L листа «Расчёт»")
    result = {}
    for n in range(2, grid.height + 1):
        if n % 128 == 0:
            checkpoint(0, None)
        row = grid.line(n)
        if not row:
            continue
        if (
            not all(flat(row.get(k)) for k in "BCDEFHJKL")
            or any(str(v).startswith("=") for v in row.values())
            or not isinstance(row["J"], (int, float))
            or row["J"] <= 0
        ):
            raise SourceFormatError(
                f"Расчёт:{n}: неполная запись или отсутствует числовая базовая цена"
            )
        result[n] = row
    return result


def commercial(base, day, kind, discounts):
    terms = dict(
        price_date=day.isoformat(),
        base_without_vat=cents(base),
        additional_prices={BASE: cents(base)},
        discount_basis="supplier_base",
        discount_source=discounts["basis"],
        discount_scope="Вся комплектация",
        price_labels={"price_without_vat": "Закупочная цена без НДС"},
    )
    if not kind:
        label = "Скидка не подтверждена"
        terms.update(
            unconfirmed_price=True,
            price_status_label=label,
            price_labels={BASE: f"{BASE} · {label.lower()}"},
        )
        return None, terms
    discount = decimal(discounts[kind], "скидка")
    if discount >= 100:
        raise SourceFormatError("Проверьте процент скидки источника")
    terms.update(discount_percent=decimal_text(discount), discount_group=kind)
    return cents(base * (1 - discount / 100)), terms


def title(data, facts):
    name = f"{facts['Вид']} {data['C']}"
    if model := facts.get("Модельное исполнение"):
        name += " " + model
    parts = [name, "серия " + data["D"], "DN" + data["E"]]
    if pressure := facts.get("Номинальное давление"):
        parts.extend(["PN" + pressure, facts["Рабочее давление"].replace(".", ",") + " МПа"])
    parts.append(data["H"].split()[0])
    if TEMP in facts:
        parts.append(facts[TEMP] + " °C")
    if data["C"] != "РА":
        if data["F"] == "0":
            parts.append("под привод")
        else:
            if MODEL in facts:
                parts.append(" ".join(filter(None, [facts.get(MAKER), facts[MODEL]])))
            parts.append("привод " + data["F"])
        if data["G"] == "1F":
            parts.append("исполнение 1F")
    return ", ".join(parts)


def position(n, raw, matrices, config, day):
    data = {k: flat(raw.get(k)) for k in "BCDEFGHIJKL"}
    if not re.fullmatch(r"0|[12]\.\d{4}", data["F"]):
        raise ValueError("Код привода должен быть сохранён полностью")
    errors = []
    facts, parts = valve_facts(data, errors)
    matches = matrices.by_row.get(n, [])
    drive, kind = drive_facts(data, parts, matches, matrices.drives.get(data["F"], []), errors)
    facts.update(drive)
    if not kind:
        errors.append("Модель привода и скидка не подтверждены")
    if LIMIT in facts and int(facts[TEMP]) > int(facts[LIMIT]):
        facts["Конструктивное примечание"] = errors[-1]
    params = [characteristic(k, v) for k, v in facts.items()]
    amount, terms = commercial(Decimal(data["J"]), day, kind, config["kpsr_discounts"])
    body = dict(
        name=title(data, facts),
        brand="КПСР",
        manufacturer="ООО «КПСР Групп»",
        series=data["D"],
        unit="шт",
        price_unit="шт",
        price_quantity="1",
        vat_mode="excluded",
        currency="RUB",
    )
    if amount:
        body["price_without_vat"] = amount
    row = product_row(body, {}, "Расчёт", n, chosen="price_without_vat")
    identity = [data[k] for k in "BCDEFGHIL"]
    row["source_key"] = "kpsr-" + fingerprint(identity)
    row["values"].update(
        discount_included=True if amount else None,
        category_path=[data["C"], data["B"], "Серия " + data["D"]],
        size="DN" + data["E"],
        execution=data["G"],
        variant=data["I"],
        configuration=data["L"] if parts else None,
    )
    if KV in facts and parts.get("climate") not in (None, "У") and data["C"] != "РА":
        row["values"]["mpn"] = data["L"]
    row["raw"].update(
        columns=raw,
        record_number=data["K"],
        marking=data["L"],
        filename=config.get("original_filename"),
        param=params,
        source_terms=terms,
        matrix_rows=matches,
        issues=errors,
        components=parts,
        discount_cells=matrices.discounts,
    )
    return row


class KpsrParser(GenericParser):
    version = "kpsr-xlsm-v1"
    allow_xlsm = True

    def read_book(self, book, archive, config, checkpoint) -> SourcePriceList:
        discounts = config.get("kpsr_discounts") or {}
        if not all(discounts.get(k) is not None for k in ("regada", "standard", "basis")):
            raise SourceFormatError("Задайте индивидуальные условия прайса КПСР")
        tables = {
            g.title: g for g in grids(book, archive, self.settings, checkpoint, include_hidden=True)
        }
        if not {"Расчёт", *LAYOUT} <= tables.keys():
            raise SourceFormatError("Отсутствует «Расчёт» или вспомогательная матрица КПСР")
        data = records(tables["Расчёт"], checkpoint)
        matrices = Matrices()
        day = matrices.scan(archive, tables, data, checkpoint)
        rows = []
        issues = []
        counts = Counter()
        groups = Counter()
        types = Counter()
        unknown = Counter()
        stamps = Counter()
        combinations = set()
        numbers = set()
        for n, raw in data.items():
            try:
                row = position(n, raw, matrices, config, day)
            except (ValueError, KeyError, IndexError) as exc:
                raise SourceFormatError(f"Расчёт:{n}: {exc}") from exc
            detail = row["raw"]
            groups[raw["B"]] += 1
            types[raw["C"]] += 1
            stamps[raw["L"]] += 1
            combinations.add(tuple(flat(raw.get(k)) for k in "BCDEFGHI"))
            numbers.add(flat(raw["K"]))
            counts["incomplete_labels"] += not detail["components"]
            counts["special_gate"] += raw.get("G") == "1F"
            counts["family_11"] += flat(raw["F"]).startswith("1.1")
            counts["parameter_count"] += len(detail["param"])
            counts["drive_limit_conflicts"] += any(
                f["name"] == "Конструктивное примечание" for f in detail["param"]
            )
            price = detail["source_terms"]
            counts[price.get("discount_group", "unconfirmed")] += 1
            if price.get("unconfirmed_price"):
                unknown[raw["F"]] += 1
            if detail["issues"]:
                issues.append(dict(sheet="Расчёт", row=n, message=". ".join(detail["issues"])))
            rows.append(row)
            if len(rows) % 128 == 0:
                checkpoint(len(rows), None)
        extra = dict(
            counts,
            sheets=len(tables),
            hidden_sheets=sum(s.sheet_state != "visible" for s in book.worksheets),
            groups=dict(groups),
            product_types=dict(types),
            positive_base_prices=len(rows),
            distinct_numbers=len(numbers),
            distinct_combinations=len(combinations),
            distinct_labels=len(stamps),
            repeated_labels=sum(v > 1 for v in stamps.values()),
            unknown_drive_codes=dict(unknown),
            matrices=dict(matrices.stats),
            confirmed_matrix_rows=len(matrices.by_row),
            accessories=matrices.accessories,
            matrix_discounts=matrices.discounts,
        )
        return replace(finish(rows, self.version, checkpoint, extra, issues), price_date=day)
