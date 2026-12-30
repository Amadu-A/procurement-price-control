# app/infrastructure/sources/ridan/special_commercial.py
"""PL01R. Границы блока по шапке, наследование только по merge ссылке."""

import re
from collections import Counter
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from string import ascii_uppercase

from .special_common import Record, amount, clean, fact, parameter, result
from .special_xlsx import Sheet, worksheets


def _formula(expression: str, reference: str, net: str | None) -> str | None:
    """Белый список двух скалярных операций. Никакого выполнения формул книги."""
    if not net or len(expression) > 80:
        return None
    wrapped = re.fullmatch(r"=ROUND\(([^,]+),(\d)\)", expression, re.I)
    body = wrapped[1] if wrapped else expression.removeprefix("=")
    if not (match := re.fullmatch(re.escape(reference) + r"\*(\d{1,2}(?:\.\d{1,6})?)", body)):
        return None
    number = Decimal(net) * Decimal(match[1])
    if wrapped:
        number = number.quantize(Decimal(1).scaleb(-int(wrapped[2])), rounding=ROUND_HALF_UP)
    return amount(format(number, "f"))


def _price(raw: Record, i: int, vat: str | None) -> tuple[str | None, str | None, str]:
    net = amount(raw["net_cached"])
    gross = amount(raw["gross_cached"])
    if raw["gross_cached"] is None and raw["formula"]:
        gross = _formula(raw["formula"], f"{raw['net_column']}{i}", net)
        raw["recalculated"] = gross is not None
    if not net or not gross:
        raw["reason"] = "Не удалось надёжно прочитать пару сумм"
        return net, gross, "missing"
    if vat and abs(Decimal(net) * (1 + Decimal(vat) / 100) - Decimal(gross)) > Decimal("0.011"):
        raw["reason"] = (
            f"Сумма с НДС противоречит явной ставке {vat}% в шапке. Формула {raw['formula']}"
        )
        return net, gross, "conflict"
    return net, gross, "numeric"


def _notes(s: Sheet, last: int) -> dict[str, str]:
    notes = {}
    for i, rec in s.rows.items():
        if i <= last or not rec.get("A", "").startswith("*"):
            continue
        text = rec["A"]
        if "при следующих условиях" in text:
            for j in range(i + 1, i + 8):
                continuation = s.rows.get(j, {})
                if list(continuation) != ["A"] or continuation["A"].startswith("*"):
                    break
                text += " " + continuation["A"]
        notes[f"A{i}"] = text
    return notes


def _block(s: Sheet, h: int, stop: int, previous: int) -> Record:
    top = s.rows[h]
    code = next(col for col, v in top.items() if v.lower() == "кодовый номер")
    sub = s.rows.get(h + 1, {})
    net = next((col for col, v in sub.items() if v.lower() == "без ндс"), None)
    gross = next((col for col, v in sub.items() if v.lower().startswith("с ндс")), None)
    label = top.get(net, "")
    if not net or not gross or not re.fullmatch(r"Цена, (?:у\.е\.|EUR)(?: за 1 шт)?", label):
        raise ValueError(f"{s.title}!{h} — изменена шапка цен")
    starts = [
        i
        for i in s.rows
        if h + 1 < i < stop and re.fullmatch(r"[A-Z0-9-]{4,}", s.rows[i].get(code, ""))
    ]
    if not starts or starts[0] - h > 5:
        raise ValueError(f"{s.title}!{h} — пропали товары или изменилась шапка")
    first = starts[0]
    headers = {}
    for col in ascii_uppercase[: ascii_uppercase.index(net)]:
        names = [s.lookup(k, col)[0] for k in range(h, first)]
        headers[col] = " / ".join(dict.fromkeys(t for t in names if t))
    titles = [
        (i, r["A"])
        for i, r in s.rows.items()
        if previous < i < h
        and "A" in r
        and len(r) == 1
        and len(r["A"]) <= 180
        and not r["A"].startswith(("*", "PL01R."))
    ]
    section = next(
        (
            r["A"]
            for i, r in s.rows.items()
            if i < h and "A" in r and len(r) == 1 and not r["A"].startswith("PL01R.")
        ),
        "",
    )
    group = titles[-1][1] if titles else ""
    common = {
        f"{col}{i}": value
        for i, r in s.rows.items()
        if titles and titles[-1][0] < i < h
        for col, value in r.items()
    }
    return {
        "sheet": s.title,
        "header_row": h,
        "first": first,
        "last": starts[-1],
        "header": headers,
        "original_headers": [s.rows.get(i, {}) for i in range(h, first)],
        "section": section,
        "context": titles,
        "group": group,
        "common": common,
        "notes": _notes(s, starts[-1]),
        "code_column": code,
        "net_column": net,
        "gross_column": gross,
        "price_header": label,
        "vat_header": sub[gross],
    }


def _facts(s: Sheet, i: int, b: Record) -> tuple[list[Record], str, str | None]:
    model = ""
    pack = None
    params = []
    seen = set()
    for col, title in b["header"].items():
        if col == b["code_column"] or not title:
            continue
        value, addr = s.lookup(i, col)
        if value in ("", "-", "—", "–") or (title, addr) in seen:
            continue
        seen.add((title, addr))
        if title == "Тип":
            model = value
        if "упаковке" in title:
            pack = value
        p = parameter(title, value, f"{s.title}!{addr}")
        if value.endswith('"') and p["unit"] in ("дюйм", "дюймы"):
            p["value"] = value[:-1].strip()
        params.append(p)
    for addr, text in b["common"].items():
        for label, pat, unit in (
            ("Длина капиллярной трубки", r"Длина капиллярной трубки ([\d,]+) м", "м"),
            (
                "Максимальное рабочее давление",
                r"Максимальное рабочее давление:?\s*([\d,]+) бар",
                "бар",
            ),
            (
                "Диапазон температур",
                r"Диапазон температур:\s*([^.;]+?°[CС]\s*…\s*[^.;]+?°[CС])",
                None,
            ),
            ("Степень защиты", r"\b(IP\d+)", None),
        ):
            if (m := re.search(pat, text, re.I)) and not any(p["name"] == label for p in params):
                params.append(fact(label, m[1], unit, f"{s.title}!{addr}"))
    if model.endswith("*"):
        for addr, note in b["notes"].items():
            if note.startswith("* "):
                params.append(fact("Исполнение", note.lstrip("* "), None, f"{s.title}!{addr}"))
                model = model.rstrip("*")
                break
    return params, model, pack


def _row(s: Sheet, i: int, b: Record, rate: str | None) -> Record:
    code_col = b["code_column"]
    code = s.rows[i][code_col]
    params, model, pack = _facts(s, i, b)
    group = b["group"] or model
    name = " ".join(dict.fromkeys(filter(None, (group, model, code))))
    parts = [
        f"{p['name']} {p['value']} {p['unit'] or ''}".strip()
        for p in params
        if p["name"] not in ("Тип", "Вес") and "упаковке" not in p["name"]
    ]
    if parts:
        name += ", " + ", ".join(parts[:4])
    label = b["price_header"]
    euro = "EUR" in label
    raw = s.provenance(i, code_col, b["net_column"], b["gross_column"])
    raw.update(
        header_row=b["header_row"],
        price_header=label,
        vat_header=b["vat_header"],
        section=b["section"],
        header=b["header"],
        common=b["common"],
        footnotes=b["notes"],
        context=b["context"],
        rate_condition=None if euro else rate,
        tariff="Рекомендованные розничные цены",
    )
    if euro:
        raw["review"] = "Прямая цена EUR. Условие об у.е. не применено, порядок оплаты уточнить"
    vat = m[1] if (m := re.search(r"(\d+)%", b["vat_header"])) else None
    net, gross, status = _price(raw, i, vat)
    return {
        "sheet": s.title,
        "row": i,
        "cell": f"{code_col}{i}",
        "code": code,
        "model": model or None,
        "group": " / ".join(dict.fromkeys(filter(None, (b["section"], group)))),
        "name": clean(name),
        "original": model or group,
        "params": params,
        "pack": pack,
        "unit": "шт" if "за 1 шт" in label else None,
        "availability": next(
            (v.lstrip("* -") for v in b["notes"].values() if "исчерпания остатков" in v), None
        ),
        "currency": "EUR" if euro else "у.е.",
        "net": net,
        "gross": gross,
        "vat_rate": vat,
        "status": status,
        "raw": raw,
        "hidden": s.hidden or i in s.hidden_rows,
    }


def commercial(path: Path) -> Record:
    tables, rows, sheets = [], [], []
    dates = {}
    for s in worksheets(path):
        sheets.append(s.title)
        if s.title == "Оглавление":
            continue
        rate = next((t for v in s.rows.values() for t in v.values() if "1 у.е. =" in t), None)
        for i, v in s.rows.items():
            if "Рекомендованные розничные цены" in v.values():
                for col, t in v.items():
                    if re.match(r"\d{4}-\d\d-\d\d", t):
                        dates[f"{s.title}!{col}{i}"] = t[:10]
        headers = [
            i for i, v in s.rows.items() if any(t.lower() == "кодовый номер" for t in v.values())
        ]
        if not headers:
            raise ValueError(f"{s.title} — отсутствует таблица PL01R")
        previous = 0
        for h, stop in zip(headers, [*headers[1:], max(s.rows) + 1], strict=True):
            block = _block(s, h, stop, previous)
            block["rate_condition"] = rate
            count = 0
            for i, v in s.rows.items():
                if not block["first"] <= i < stop:
                    continue
                code = v.get(block["code_column"], "")
                if not re.fullmatch(r"[A-Z0-9-]{4,}", code):
                    if v.get(block["net_column"]) and amount(v.get(block["gross_column"])):
                        raise ValueError(f"{s.title}!{i} — цена без кода")
                    continue
                rows.append(_row(s, i, block, rate))
                count += 1
                previous = i
            block["rows"] = count
            tables.append(block)
    if len(set(dates.values())) > 1:
        raise ValueError("Разные даты редакции PL01R в колонтитулах")
    filename = re.search(r"(\d\d)_(\d\d)_(\d{4})", path.name)
    return result(
        "XLSX PL01R, шапки до первой строки, только явные объединения",
        rows,
        [],
        tables,
        date=next(iter(dates.values()), None),
        sheets=sheets,
        footers=dates,
        filename_date="-".join(reversed(filename.groups())) if filename else None,
        formulas=sum(bool(r["raw"]["formula"]) for r in rows),
        rounded=sum("ROUND" in (r["raw"]["formula"] or "") for r in rows),
        price_headers=dict(Counter(r["raw"]["price_header"] for r in rows)),
    )
