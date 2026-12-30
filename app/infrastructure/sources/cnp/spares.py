# app/infrastructure/sources/cnp/spares.py
"""ЗИП CNP. Границы блоков, графы совместимости и исходные лексемы стоимости."""

import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from lxml import etree
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from app.application.source_ports import SourceFormatError
from app.domain.catalog import fingerprint, normalized
from app.infrastructure.sources.matrix_book import Grid, grids
from app.infrastructure.sources.santech.rules import dates
from app.infrastructure.sources.vzlet_armatura import numeric_cells


def _price(raw: str, numeric: bool) -> tuple[str, str | None]:
    """Распознаёт только явные суммы. Нулевая цена не даёт бесплатной позиции."""
    if not raw:
        return "missing", None
    if raw.casefold() == "по запросу":
        return "on_request", None
    if numeric:
        amount = Decimal(raw)
        kind = "number_positive"
    elif match := re.fullmatch(r"(\d+(?:[,.]\d+)?)\s*(?:\$|USD)", raw, re.I):
        amount = Decimal(match[1].replace(",", "."))
        kind = "text_usd_positive"
    else:
        return "invalid", None
    if not amount.is_finite() or not 0 <= amount < 10**12:
        return "invalid", None
    if not amount:
        return "zero", None
    return kind, format(amount, "f")


def _counts(grid: Grid, row: int, kind: str, stats: Counter) -> None:
    if kind == "missing":
        stats["nonempty_row_without_price_cell"] += 1
    else:
        stats[kind] += 1
        if not grid.text(row, "F", direct=True):
            stats[kind + "_empty_F"] += 1
    if grid.text(row, "G", direct=True):
        stats["code_rows"] += 1


def _amount(grid: Grid, row: int, column: str, numbers: dict) -> tuple[str, str | None, str]:
    cell = grid.cell(row, column)
    if not cell or cell.column_letter != column:
        return "missing", None, ""
    if cell.data_type in ("e", "b"):
        return "invalid", None, grid.text(row, column)
    raw = numbers.get(cell.row, {}).get(column)
    numeric = raw is not None
    if not numeric:
        raw = grid.text(row, column)
    kind, price = _price(raw, numeric)
    return kind, price, raw


@dataclass(frozen=True)
class Header:
    mode: str
    row: int
    title: str
    motor: str

    @property
    def column(self) -> str:
        return "E" if self.mode == "SDS" else "D"


def _header(grid: Grid, n: int, effective: date) -> Header | None:
    a, b, c, d, e, f, g = (grid.text(n, k, direct=True) for k in "ABCDEFG")
    if (
        not any(text.casefold().startswith("розни") for text in (d, e))
        and f != "Наименование"
        and b not in {"Номер по схеме", "Насос"}
    ):
        return None
    if b == "Номер по схеме" and c == "Материал" and e == "Количество в насосе":
        mode = "diagram"
    elif (
        b.startswith("Мощность двигателя")
        and c == "Расположение подшипника"
        and e == "Количество в двигателе"
    ):
        mode = "bearings"
    elif (b, c, d) == ("Насос", "Описание", "Материал"):
        mode = "SDS"
    else:
        raise SourceFormatError(f"{grid.title}:{n}: неизвестная раскладка таблицы ЗИП")
    money = e if mode == "SDS" else d
    if f != "Наименование" or g != "Код 1С" or not re.match(r"Розни[цк]а\s+USD\b", money, re.I):
        raise SourceFormatError(f"{grid.title}:{n}: не подтверждены графы и тариф ЗИП")
    if dates(money) != {effective}:
        raise SourceFormatError(f"{grid.title}:{n}: дата в шапке ЗИП расходится с публикацией")
    # Перед таблицей подшипников и общими запчастями в A стоит рекомендация.
    title = a if mode == "diagram" and not a.startswith("Рекомендуемый") else grid.title
    return Header(mode, n, title or grid.title, b if mode == "bearings" else "")


def _part_name(cells: dict[str, str], peers: list[tuple[int, str]]) -> tuple[str, str]:
    """Не переносит модель, размер или температуру из другой строки чертежа."""
    if cells["F"]:
        return cells["F"], "F"
    if match := re.search(r"\bУплотнительное кольцо №\s*[\w-]+ для .+", cells["H"], re.I):
        return match[0], "H"
    if (
        cells["B"]
        and cells["C"]
        and re.search(r"\bдо\s*\d+\s*°?[СC]\b", cells["H"])
        and len(peers) >= 2
        and all(value.startswith("Торцевое уплотнение") for _, value in peers)
    ):
        return "Торцевое уплотнение", "тип по номеру узла + B/C/H"
    if re.fullmatch(r"1\s+комплект", cells["E"], re.I) and "," in cells["B"] and cells["C"]:
        return "Комплект", "E + перечень позиций B + материал C"
    return "", ""


def _sds_mismatch(pump: str, name: str) -> bool:
    """Обозначения MF, F и базовый насос могут входить в один перечень применимости."""
    number = re.fullmatch(r"SDS\s*[MF]*(\d+(?:\.\d+)?)", pump, re.I)
    details = re.search(r"\bдля\s+SDS(.+)$", name, re.I)
    return bool(number and details and number[1] not in re.findall(r"\d+(?:\.\d+)?", details[1]))


def _cells(grid: Grid, n: int) -> dict[str, str]:
    return {
        col: grid.text(n, col) if grid.anchor(n, col).startswith(col) else "" for col in "BCDEFGHI"
    }


def _scope(header: Header, cells: dict[str, str]) -> str:
    if header.mode == "bearings":
        poles = re.search(r"для\s+([^)]+)", header.motor)
        motor = cells["B"] + (f" ({poles[1]})" if poles else "")
        return f"{header.title}, двигатель {motor}, {cells['C']}"
    return cells["B"] if header.mode == "SDS" else header.title


def _read_block(
    grid: Grid, numbers: dict, header: Header, end: int, stats: Counter, report: dict
) -> Iterator[dict]:
    peers = defaultdict(list)
    footnotes = []
    for n in range(header.row + 1, end):
        if grid.text(n, "A").startswith("*"):
            footnotes.append(grid.text(n, "A"))
        if header.mode == "diagram" and (name := grid.text(n, "F")):
            peers[grid.text(n, "B")].append((n, name))
    count = 0
    for n in range(header.row + 1, end):
        original = grid.line(n)
        if not original:
            continue
        if any(grid.cell(n, col, direct=True).data_type == "f" for col in original):
            raise SourceFormatError(
                f"{grid.title}:{n}: вместо исходных значений ЗИП получена формула"
            )
        cells = _cells(grid, n)
        kind, price, raw = _amount(grid, n, header.column, numbers)
        _counts(grid, n, kind, stats)
        ref = dict(
            sheet=grid.title,
            row=n,
            header=header.row,
            block=header.title,
            mode=header.mode,
            cell=f"{header.column}{n}",
            original=original,
            price_raw=raw,
            price_kind=kind,
            merged={k: grid.anchor(n, k) for k, v in cells.items() if v and k not in original},
        )
        if kind == "invalid":
            raise SourceFormatError(
                f"{grid.title}!{header.column}{n}: неизвестный формат суммы ЗИП"
            )
        if header.mode == "SDS" and not cells["B"] and not raw:
            report["excluded"].append(dict(**ref, reason="Пояснение вне таблицы насосов"))
            continue
        others = peers[cells["B"]] if header.mode == "diagram" else []
        name, origin = _part_name(cells, others)
        if header.mode == "SDS" and not name and cells["C"] and cells["B"]:
            name, origin = cells["C"], "C"
        if not name:
            reason = "Нет однозначного наименования детали в F и описании"
            if not raw and not any(cells[k] for k in "CFG"):
                reason = "Легенда или пояснение"
            report["excluded"].append(dict(**ref, reason=reason))
            continue
        if header.mode == "SDS" and (not cells["B"] or _sds_mismatch(cells["B"], name)):
            report["excluded"].append(
                dict(**ref, reason="Не подтверждена применимость SDS по B и F")
            )
            continue
        if header.mode == "bearings" and (
            not cells["B"] or not re.fullmatch("N?DE[*]?", cells["C"])
        ):
            raise SourceFormatError(f"{grid.title}:{n}: неизвестная применимость подшипника")
        if origin.startswith("тип"):
            ref["support_rows"] = [row for row, _ in others]
        if cells["C"].endswith("*"):
            ref["footnotes"] = footnotes
        code = cells["G"]
        bearing = header.mode == "bearings"
        material = "" if bearing else cells["D" if header.mode == "SDS" else "C"]
        position = cells["B"] if header.mode == "diagram" else ""
        desc = cells["C"] if header.mode == "SDS" else ""
        scope = _scope(header, cells)
        note = cells["H"]
        key = (header.mode, name, material, position, desc, note, code)
        # Номер по схеме и материал без названия имеют смысл только внутри конкретного насоса.
        if origin not in ("F", "H") or (not material.strip("-") and " " not in name):
            key += (scope,)
        count += 1
        yield dict(
            key=tuple(normalized(k) for k in key),
            name=name,
            price=price,
            ref=dict(**ref, scope=scope, name_origin=origin),
            material=material,
            position=position,
            code=code,
            desc=desc,
            note=note,
            location=cells["C"] if bearing else "",
        )
    if not count:
        raise SourceFormatError(f"{grid.title}:{header.row}: опустел блок ЗИП")


def _sheet(grid: Grid, numbers: dict, effective: date, report: dict) -> Iterator[dict]:
    headers = [h for n in range(1, grid.height + 1) if (h := _header(grid, n, effective))]
    if not headers:
        raise SourceFormatError(f"{grid.title}: нет шапки таблицы ЗИП")
    stats = Counter(headers=len(headers), misspelled_retail=0)
    info = dict(sheet=grid.title, counts=stats, section_start_and_type=[])
    report["sheets"].append(info)
    for i, header in enumerate(headers):
        stats[header.mode] += 1
        stats["misspelled_retail"] += int(
            "розника" in grid.text(header.row, header.column).casefold()
        )
        info["section_start_and_type"].append([header.row, header.mode])
        end = headers[i + 1].row if i + 1 < len(headers) else grid.height + 1
        yield from _read_block(grid, numbers, header, end, stats, report)
    report["totals"].update(stats)


def _identity_groups(rows: list[dict], report: dict) -> Iterator[tuple[tuple, list[dict]]]:
    # Код склада подтверждает совместимость только в сочетании с полным обозначением.
    # Отсутствие кода в одном из повторов подшипника не создаёт ещё одну деталь.
    codes = defaultdict(set)
    for row in rows:
        if row["code"] and row["ref"]["mode"] == "bearings":
            codes[row["key"][:-1]].add(row["code"])
    groups = defaultdict(list)
    by_code = defaultdict(set)
    for row in rows:
        key = row["key"]
        if key[0] == "bearings" and len(codes[key[:-1]]) == 1:
            key = key[:-1]
        groups[key].append(row)
        if row["code"]:
            by_code[row["code"]].add(row["name"])
    report["codes_distinct"] = len(by_code)
    report["code_names"] = {code: sorted(names) for code, names in by_code.items()}
    for key, items in groups.items():
        by_scope = defaultdict(list)
        for part in items:
            by_scope[part["ref"]["scope"]].append(part)
        if len({_tariff(part) for part in items}) == 1:
            yield key, items
            continue
        report["conflicts"].append(
            dict(
                reason="Разные условия розницы, проверка по применимости",
                rows=[p["ref"] for p in items],
            )
        )
        agreed = defaultdict(list)
        for parts in by_scope.values():
            if len({_tariff(part) for part in parts}) > 1:
                for part in parts:
                    report["excluded"].append(
                        dict(
                            **part["ref"],
                            reason="Разные цены при совпадающем исполнении и применимости",
                        )
                    )
            else:
                agreed[_tariff(parts[0])].extend(parts)
        for i, parts in enumerate(
            sorted(agreed.values(), key=lambda g: min(p["ref"]["scope"] for p in g))
        ):
            scopes = sorted({part["ref"]["scope"] for part in parts})
            yield ((*key, scopes) if i else key), parts


def _tariff(part: dict) -> str | Decimal:
    return Decimal(part["price"]) if part["price"] else part["ref"]["price_kind"]


def _offer(key: tuple, items: list[dict]) -> dict:
    refs = sorted((p["ref"] for p in items), key=lambda r: (r["sheet"], r["row"]))
    ref = refs[0]
    part = min(items, key=lambda p: (p["name"], p["note"]))
    name, material, position = part["name"], part["material"], part["position"]
    code = next((p["code"] for p in items if p["code"]), None)
    note, desc, price = part["note"], part["desc"], part["price"]
    scopes = sorted({r["scope"] for r in refs})
    locations = sorted({p["location"] for p in items if p["location"]})
    params = []

    def add(label: str, value: str) -> None:
        if value and value not in ("-", "б/н"):
            params.append(dict(name=label, value=value, unit=None))

    title = [name]
    if material and material != "-":
        field = "Исполнение" if "торцевое уплотнение" in name.casefold() else "Материал"
        add(field, material)
        if material.casefold() not in name.casefold():
            title.append(material)
    if position and position != "б/н" and "№" not in name:
        title.append("по схеме №" + position)
    add("Описание", desc)
    if locations:
        add("Расположение", ", ".join(locations))
        title.append("/".join(locations))
        if match := re.fullmatch(r"Подшипник\s+(\w+)", name, re.I):
            add("Типоразмер", match[1])
    add("Применимость", "; ".join(scopes))
    if not locations and len(scopes) <= 3 and "для " not in name.casefold():
        title.append("для " + ", ".join(scopes))
    if ref["name_origin"].startswith("тип"):
        title.append(note)
    conditions = {f for r in refs for f in r.get("footnotes", [])}
    if note:
        conditions.add(note)
    sheet, row = ref["sheet"], ref["row"]
    terms = dict(
        cnp=True,
        section=sheet,
        sheet=sheet,
        row=row,
        conditions=sorted(conditions),
        price_kind=ref["price_kind"],
        supplier_code=code,
    )
    status = (
        "numeric" if price else "on_request" if ref["price_kind"] == "on_request" else "missing"
    )
    values = dict(
        article=None,
        model=None,
        name=", ".join(title),
        brand="CNP",
        currency="USD",
        vat_mode="unknown",
        listed_price=price,
        retail_price=price,
        price_flags={"listed_price": status},
    )
    raw = dict(
        cnp=True,
        param=params,
        source_terms=terms,
        references=refs,
        part_name=name,
        diagram_position=position,
        supplier_code=code,
    )
    return dict(
        sheet=sheet,
        row=row,
        source_key="cnp_spares:" + fingerprint(key),
        primary=True,
        values=values,
        raw=raw,
    )


@dataclass(frozen=True)
class _Bounds:
    """Ограничения адаптера на структуру после внешней проверки ZIP."""

    upload_max_sheets: int = 32
    upload_max_rows: int = 50_000
    upload_max_cells: int = 1_000_000


def parse(xlsx: Path, effective: date, report: dict) -> Iterator[dict]:
    """Проверяет все блоки и формирует одну запись на повторяющуюся деталь с её применимостями."""
    report.update(totals=Counter(), sheets=[], excluded=[], conflicts=[])
    rows = []
    try:
        with xlsx.open("rb") as stream, ZipFile(xlsx) as archive:
            book = load_workbook(stream, read_only=True, data_only=False, keep_links=False)
            try:
                tables = grids(book, archive, _Bounds(), lambda *_: None, include_hidden=True)
                for grid, sheet in zip(tables, book.worksheets, strict=True):
                    rows.extend(_sheet(grid, numeric_cells(archive, sheet), effective, report))
            finally:
                book.close()
    except SourceFormatError:
        raise
    except (
        BadZipFile,
        InvalidFileException,
        InvalidOperation,
        KeyError,
        OSError,
        ValueError,
        etree.LxmlError,
    ) as exc:
        raise SourceFormatError("Повреждённая книга ЗИП CNP") from exc
    groups = list(_identity_groups(rows, report))
    if not groups:
        raise SourceFormatError("ЗИП CNP не содержит однозначных товарных строк")
    report.update(unique_items=len(groups), repeat_rows=sum(len(v) - 1 for _, v in groups))
    offers = [_offer(key, items) for key, items in groups]
    for label in ("Применимость", "Условие", "Код поставщика"):
        names = Counter(r["values"]["name"] for r in offers)
        for offer in offers:
            values, raw = offer["values"], offer["raw"]
            if names[values["name"]] == 1:
                continue
            if label == "Применимость":
                text = ", ".join(sorted({ref["scope"] for ref in raw["references"]}))
            elif label == "Условие":
                text = "; ".join(raw["source_terms"]["conditions"])
            else:
                text = raw["supplier_code"]
            if text and (label == "Применимость" or text not in values["name"]):
                values["name"] += f", {label.lower()}: {text}"
    yield from offers
