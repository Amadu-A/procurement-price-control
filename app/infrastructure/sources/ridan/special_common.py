# app/infrastructure/sources/ridan/special_common.py
"""Значения, адреса и контроль покрытия отдельных прайсов Ридан."""

import re
from collections import Counter
from decimal import Decimal
from typing import Any

type Record = dict[str, Any]


def clean(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float):
        return format(Decimal(f"{value:.15g}"), "f")
    return " ".join(str(value).split())


def amount(value: object) -> str | None:
    text = clean(value).replace(" ", "").replace(",", ".")
    if re.fullmatch(r"\d{1,15}(?:\.\d{1,20})?", text) and Decimal(text) > 0:
        return text
    return None


def fact(name: str, value: str, unit: str | None, source: str, **extra: object) -> Record:
    return {"name": name, "value": value, "unit": unit, "source": source, **extra}


def parameter(header: str, value: str, source: str) -> Record:
    units = r"°[CС]|кВт|Вт|бар|Па|мм|м|дюймы?|кг|шт\.?|[KК]|А|В|м[3³]/ч|ppm|%|мкм|с"
    m = re.search(rf"(?:, | / )({units})\*?(?= / |$| Диапазон)", header)
    if m:
        name = (header[: m.start()] + header[m.end() :]).strip()
        return fact(name, value, m[1].replace("°С", "°C").rstrip("."), source)
    return fact(header, value, None, source)


def result(
    method: str,
    rows: list[Record],
    links: list[Record],
    tables: list[Record],
    date: str | None = None,
    **info: Any,
) -> Record:
    if not rows:
        raise ValueError(f"{method} — нет товарных строк")
    counts = Counter(row["code"] for row in rows if row["code"])
    for row in rows:
        row.setdefault(
            "status", "numeric" if any(row.get(k) for k in ("net", "gross", "rub")) else "missing"
        )

    def position(r: Record) -> Record:
        return {
            k: r[k]
            for k in ("sheet", "row", "page", "cell", "code", "net", "gross", "rub", "status")
            if k in r
        }

    report = {
        "method": method,
        "tables": tables,
        "rows": len(rows),
        "unique_codes": len(counts),
        "status": dict(Counter(r["status"] for r in rows)),
        "duplicates": [position(r) for r in rows if counts[r["code"]] > 1],
        "exceptions": [
            {**position(r), "reason": r["raw"].get("reason") or r["raw"].get("review")}
            for r in rows
            if r["status"] != "numeric" or r["raw"].get("review")
        ],
        "samples": [position(rows[i]) for i in sorted({0, len(rows) // 2, len(rows) - 1})],
        "links": len(links),
        **info,
    }
    return {"date": date, "rows": rows, "links": links, "report": report}
