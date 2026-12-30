# app/infrastructure/sources/ridan/thermal_books.py
"""Значения и происхождение строк комплекта RP.HE без пересчёта формул Excel."""

import re
from collections import Counter
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

from defusedxml.ElementTree import fromstring
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter as letter
from openpyxl.utils import range_boundaries
from openpyxl.worksheet._read_only import ReadOnlyWorksheet

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_MONEY = re.compile(r"[0-9]{1,14}(?:[.,][0-9]{1,24})?")
_STATUS = {"1", "2", "3"}


def _text(cell, strings: list) -> str:
    raw = cell.findtext(_NS + "v") or ""
    if cell.get("t") == "s":
        raw = strings[int(raw)]
    elif cell.get("t") == "inlineStr":
        raw = "".join(t.text or "" for t in cell.iter(_NS + "t"))
    return " ".join(raw.split())


def _cells(z: ZipFile, ws: ReadOnlyWorksheet) -> tuple[dict, dict, set, list]:
    # Оформление до строки 1048576. Читаем фактические ячейки из XML с их
    # десятичной записью, не итерируемся по площади листа и не загружаем картинки.
    sheet = fromstring(z.read(ws._worksheet_path), forbid_dtd=True)
    data, formulas, hidden = {}, {}, set()
    for row in sheet.iter(_NS + "row"):
        n = int(row.get("r"))
        if row.get("hidden") in {"true", "1"}:
            hidden.add(n)
        values = {}
        for cell in row.iter(_NS + "c"):
            address = cell.attrib["r"]
            value = _text(cell, ws._shared_strings)
            if value:
                values[range_boundaries(address)[0]] = value
            formula = cell.find(_NS + "f")
            if formula is not None:
                formulas[address] = formula.text or "shared"
                if not value:
                    raise ValueError(f"{ws.title}!{address} — в формуле нет сохранённой суммы")
        if values:
            data[n] = values
    merges = [m.get("ref") for m in sheet.iter(_NS + "mergeCell")]
    for ref in merges:
        col, first, _, last = range_boundaries(ref)
        if last - first > 20000:
            raise ValueError(f"{ws.title} — слишком большая объединённая область {ref}")
        if value := data.get(first, {}).get(col):
            for n in range(first + 1, last + 1):
                if n in data:
                    data[n].setdefault(col, value)
    return data, formulas, hidden, merges


def _header(values: dict[int, str], row: int) -> dict | None:
    def find(label: str) -> int | None:
        return next((i for i, t in values.items() if label in t.casefold()), None)

    if not (code := find("кодовый номер")):
        return None
    net = find("цена без ндс")
    gross = find("цена с ндс")
    if (
        not net
        or gross != net + 1
        or any("у.е." not in values[c].lower().replace(" ", "") for c in (net, gross))
    ):
        raise ValueError(f"RP.HE — изменена шапка цен, строка {row}")
    return dict(
        row=row,
        code=code,
        net=net,
        gross=gross,
        discount=find("группа скидок"),
        pack=find("в упаковке"),
        availability=find("наличие"),
        labels={letter(i): t for i, t in values.items()},
    )


def _decimal(value: str) -> str | None:
    text = value.replace(" ", "").replace(",", ".")
    if _MONEY.fullmatch(text) and Decimal(text) > 0:
        return text
    return None


def _block(data: dict, header: dict, stop: int, profile: dict, formulas: dict, hidden: set) -> list:
    net, gross = header["net"], header["gross"]
    code = header["code"]
    status = header["availability"]
    inferred = False
    if not status and letter(gross + 1) not in header["labels"]:
        marks = {
            values[gross + 1]
            for n, values in data.items()
            if header["row"] < n < stop and gross + 1 in values and _decimal(values.get(net, ""))
        }
        if marks and marks <= _STATUS and profile["status_reference"]:
            status = gross + 1
            inferred = True
            header["inferred_column"] = letter(status)
    excluded = {code, net, gross, header["discount"], header["pack"], status}
    labels = {
        i: header["labels"][letter(i)]
        for i in range(1, net)
        if i not in excluded and letter(i) in header["labels"]
    }
    groups, rows = [], []
    previous_product = False
    for n, values in data.items():
        if not header["row"] < n < stop:
            continue
        first = values.get(code, "").strip(" *")
        if not first:
            continue
        before, after = values.get(net, ""), values.get(gross, "")
        request = first.casefold() == "по запросу"
        if request:
            if not all(t.casefold() == first.casefold() for t in (before, after)):
                raise ValueError(f"{profile['sheet']}!{n} — неполная пометка по запросу")
        elif not (_decimal(before) and _decimal(after)):
            if _decimal(before) or _decimal(after) or (before and after):
                raise ValueError(f"{profile['sheet']}!{n} — повреждена пара цен RP.HE")
            if previous_product:
                groups = []
            groups.append(first)
            previous_product = False
            if before or after:
                profile["exceptions"].append(dict(row=n, group=first, net=before, gross=after))
            continue
        previous_product = True
        mark = values.get(status)
        if mark and mark not in _STATUS:
            raise ValueError(f"{profile['sheet']}!{n} — неизвестное обозначение наличия {mark}")
        a, b = f"{letter(net)}{n}", f"{letter(gross)}{n}"
        rows.append(
            dict(
                sheet=profile["sheet"],
                row=n,
                code=None if request else first,
                cell=f"{a}:{b}",
                code_cell=f"{letter(code)}{n}",
                cols=letter(net) + letter(gross),
                net=None if request else _decimal(before),
                gross=None if request else _decimal(after),
                formulas={key: formulas[key] for key in (a, b) if key in formulas},
                status=mark,
                status_inferred_column=bool(mark and inferred),
                discount=values.get(header["discount"]),
                pack=values.get(header["pack"]),
                hidden=profile["hidden"] or n in hidden,
                header=header["row"],
                groups=groups[:],
                fields=[
                    (title, values[i], f"{letter(i)}{n}")
                    for i, title in labels.items()
                    if i in values
                ],
                values={letter(i): v for i, v in values.items()},
            )
        )
    header["count"] = len(rows)
    return rows


def _sheet(z: ZipFile, ws: ReadOnlyWorksheet) -> tuple[list, dict]:
    data, formulas, hidden, merges = _cells(z, ws)
    profile = dict(
        sheet=ws.title,
        hidden=ws.sheet_state != "visible",
        merges=merges,
        formulas=len(formulas),
        tables=[],
        exceptions=[],
        count=0,
    )
    if ws.title.strip().upper() == "НДС":
        profile.update(vat_factor=data[1][1], service=True)
        return [], profile
    headers = [h for n, v in data.items() if (h := _header(v, n))]
    notes = [
        t
        for row in data.values()
        for t in row.values()
        if "индивидуального расч" in t.lower() or re.match(r"^[123] [–-] ", t)
    ]
    profile.update(
        instructions=notes,
        tables=headers,
        status_reference=any(h["availability"] for h in headers)
        or {t[0] for t in notes if t} >= _STATUS,
    )
    result = []
    for i, header in enumerate(headers):
        stop = headers[i + 1]["row"] if i + 1 < len(headers) else max(data) + 1
        result.extend(_block(data, header, stop, profile, formulas, hidden))
    if not result and not any("индивидуального расч" in t.lower() for t in notes):
        raise ValueError(f"RP.HE — не распознан лист {ws.title}")
    profile["count"] = len(result)
    return result, profile


def parse_books(books: dict[str, bytes]) -> tuple[list[dict], list[dict]]:
    rows, reports = [], []
    for file, payload in sorted(books.items()):
        profile = dict(file=file, bytes=len(payload), sha256=sha256(payload).hexdigest(), sheets=[])
        current = []
        with ZipFile(BytesIO(payload)) as archive:
            if (
                len(archive.infolist()) > 1024
                or sum(i.file_size for i in archive.infolist()) > 64 << 20
            ):
                raise ValueError(f"RP.HE — превышен объём книги {file}")
            book = load_workbook(BytesIO(payload), read_only=True, keep_links=False, data_only=True)
            try:
                for sheet in book.worksheets:
                    parsed, info = _sheet(archive, sheet)
                    current.extend(parsed)
                    profile["sheets"].append(info)
            finally:
                book.close()
        if not current:
            raise ValueError(f"RP.HE — в книге {file} не извлечено ни одной позиции")
        for row in current:
            row["file"] = file
        codes = Counter(row["code"] for row in current if row["code"])
        profile.update(
            pairs=codes.total(),
            unique_codes=len(codes),
            on_request=len(current) - codes.total(),
            duplicates={k: v for k, v in codes.items() if v > 1},
            inferred=sum(row["status_inferred_column"] for row in current),
            samples=[current[i] for i in sorted({0, len(current) // 2, len(current) - 1})],
        )
        rows.extend(current)
        reports.append(profile)
    return rows, reports
