# app/infrastructure/sources/ridan/thermal.py
"""Сверка одной редакции RP.HE, до объединения повторных упоминаний и пересечений."""

import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from decimal import ROUND_HALF_UP, Decimal
from hashlib import file_digest
from pathlib import Path

from .thermal_books import parse_books
from .thermal_facts import description
from .thermal_pdf import parse_pdf

_COMPONENT = re.compile(r"([\w.-]+)\s*[-–—]\s*(\d+)\s*шт\b", re.I)
_PLACES = ("file", "sheet", "row", "page", "cell", "code", "net", "gross", "status")


def _money(value: str) -> Decimal:
    return Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _key(row: dict) -> tuple:
    if code := row["code"]:
        return ("mpn", code.upper())
    if "plate_m2" in row:
        values = [row[k] for k in ("model", "plate_m2", "max_m2", "dn")]
    else:
        values = [v for _, v, _ in row["fields"]]
    return ("request", values[0], *(Decimal(v.replace(",", ".")) for v in values[1:]))


def _context(candidate: dict, book: dict) -> tuple:
    model_values = {value.replace(" ", "") for _, value, _ in book["fields"]}
    group = (book["groups"] or [""])[-1]
    same = sum(v.replace(" ", "") in model_values for v in candidate["values"])
    return (
        same,
        bool(group and group == candidate["group"]),
        book["discount"] in candidate["values"],
    )


def _align(printed: list[dict], books: list[dict]) -> Iterator[tuple[dict, dict]]:
    """Мультимножества до любых решений. Совместимость и исполнение важнее порядка."""
    if Counter(map(_key, printed)) != Counter(map(_key, books)):
        raise ValueError("RP.HE — PDF и книги не совпадают по составу или повторяемости позиций")
    current = defaultdict(list)
    for paper in printed:
        current[_key(paper)].append(paper)
    for book in books:
        options = current[_key(book)]
        if len(options) == 1:
            yield book, options.pop()
            continue
        paper = max(options, key=lambda row, current=book: _context(row, current))
        options.remove(paper)
        yield book, paper


def _components(book: dict, pdf: dict, warnings: list[str]) -> tuple[list[dict], bool]:
    source = next((v for t, v, _ in book["fields"] if t == "Состав комплекта"), None)
    if not source:
        return [], False
    actual = _COMPONENT.findall(source)
    printed = _COMPONENT.findall(pdf["values"][0])
    same = bool(actual) and Counter(actual) == Counter(printed)
    if not same:
        warnings.append("Состав комплекта требует сверки с PDF")
    return [
        dict(
            kind="component",
            from_code=book["code"],
            to_code=code,
            quantity=int(n),
            unit="шт",
            comment=source,
            file=book["file"],
            sheet=book["sheet"],
            row=book["row"],
            page=pdf["page"],
            verified=same,
        )
        for code, n in actual
    ], same


def _terms(book: dict, pdf: dict, legend: dict, warnings: list[str]) -> dict:
    discount, pack = book["discount"], book["pack"]
    paper = dict(zip(pdf.get("headers", []), pdf["values"], strict=False))
    if (other := paper.get("Группа скидок")) and discount and discount != other:
        warnings.append(f"Группа скидок различается, PDF {other}, Excel {discount}")
        discount = None
    if not pack:
        # При сдвинутой шапке PL34R-CTG и другие коды не могут быть размером упаковки.
        pack = next((v for t, v in paper.items() if "в упаковке" in t and v.isdecimal()), None)
    status = pdf["status"] or book["status"]
    availability = legend.get(status)
    if pdf["status"] and book["status"] and pdf["status"] != book["status"]:
        availability = "наличие требует уточнения"
        warnings.append(availability)
    return dict(availability=availability, discount=discount, pack=pack)


def _tariff(book: dict, pdf: dict, same_kit: bool, warnings: list[str]) -> str:
    if not book["code"]:
        return "on_request"
    if not same_kit and any(t == "Состав комплекта" for t, _, _ in book["fields"]):
        return "conflict"
    net, gross = _money(book["net"]), _money(book["gross"])
    pnet, pgross = Decimal(pdf["net"]), Decimal(pdf["gross"])
    if (
        pnet == net
        and 0 < pgross < pnet
        and net < gross
        and same_kit
        and book["status"]
        and book["status"] == pdf["status"]
        and book["discount"] in pdf["values"]
        and not warnings
    ):
        warnings.append(
            f"В PDF сумма с НДС {pdf['gross']} ниже нетто. Код, состав, наличие и нетто совпали. "
            f"Принята указанная пара Excel {book['sheet']}!{book['cell']}"
        )
        return "numeric"
    if (net, gross) != (pnet, pgross) or gross < net:
        warnings.append("Расхождение цен одной редакции, автоматический выбор запрещён")
        return "conflict"
    return "numeric"


def _position(row: dict) -> dict:
    return {k: row[k] for k in _PLACES if k in row}


def _difference(row: dict) -> dict | None:
    raw = row["raw"]
    pdf, book = raw["pdf"], raw["excel"]
    reasons = [k for k in ("net", "gross") if book[k] and _money(book[k]) != Decimal(pdf[k])]
    if pdf["status"] != book["status"]:
        reasons.append("status")
    if not reasons:
        return None
    return dict(
        code=row["code"],
        differences=reasons,
        pdf={**_position(pdf), "y": pdf["y"]},
        excel=_position(book),
        decision=row["status"],
        availability=row["availability"],
        warnings=raw["warnings"],
    )


def _repeated(rows: list[dict]) -> list[dict]:
    by_code = defaultdict(list)
    for row in rows:
        if row["code"]:
            by_code[row["code"]].append(row)
    report = []
    for code, group in by_code.items():
        if len(group) < 2:
            continue
        facts = defaultdict(set)
        for row in group:
            for field in ("model", "discount", "pack", "availability"):
                if value := row.get(field):
                    facts[field].add(value.replace(" ", "").casefold())
            for param in row["params"]:
                if not param["name"].startswith("DN управляемого клапана"):
                    facts[param["name"]].add(param["value"].replace(" ", "").casefold())
            for field in ("net", "gross"):
                facts[field].add(str(_money(row[field])))
        collision = sorted(k for k, v in facts.items() if len(v) > 1)
        if collision:
            for row in group:
                row["status"] = "conflict"
                row["raw"]["warnings"].append("Различаются условия или исполнение повторов")
        report.append(
            dict(
                code=code,
                count=len(group),
                positions=[
                    {
                        **_position(r),
                        "y": r["raw"]["pdf"]["y"],
                        "model": r["model"],
                        "pack": r["pack"],
                        "discount": r["discount"],
                        "availability": r["availability"],
                        "params": r["params"],
                        "original": r["original"],
                        "group": r["group"],
                    }
                    for r in group
                ],
                conflict=collision,
                rounding_only=not collision and len({r["net"] for r in group}) > 1,
            )
        )
    return report


def _edition(date: str, books: list[dict]) -> None:
    # Не подменяем дату действия датой ZIP. При противоречии в маркировке пары
    # не склеиваем две потенциально разные редакции.
    for book in books:
        if match := re.search(r"(\d{4})[.-](\d{2})\.xlsx$", book["file"], re.I):
            if f"{match[1]}-{match[2]}" != date[:7]:
                raise ValueError("RP.HE — дата на обложке PDF и маркировка книг требуют сверки")


def parse(pdf: Path, books: dict[str, bytes]) -> dict:
    paper = parse_pdf(pdf)
    excel, reports = parse_books(books)
    _edition(paper["date"], reports)
    links = paper["links"].copy()
    rows, differences = [], []
    for book, printed in _align(paper["rows"], excel):
        warnings = []
        components, same = _components(book, printed, warnings)
        links.extend(components)
        tariff = _tariff(book, printed, same, warnings)
        terms = _terms(book, printed, paper["legend"], warnings)
        labels = description(book, printed, warnings)
        raw = dict(
            pdf=printed,
            excel=book,
            warnings=warnings,
            path=printed["path"],
            group_title=labels["group_title"],
            currency="у.е.",
            date=paper["date"],
            legend=paper["legend"],
            source_pdf=pdf.name,
            price_basis="без НДС / с НДС",
        )
        item = {
            **_position(book),
            **terms,
            **labels,
            "status": tariff,
            "page": printed["page"],
            "hidden": book["hidden"],
            "unit": None,
            "raw": raw,
        }
        if not book["code"]:
            item["variant"] = " / ".join(str(x) for x in _key(book)[1:])
        if difference := _difference(item):
            differences.append(difference)
        rows.append(item)
    repeated = _repeated(rows)
    positions = [0, len(rows) // 2, len(rows) - 1]
    numeric = [r for r in paper["rows"] if r["code"]]
    counts = Counter(r["status"] or "unknown" for r in numeric)
    with pdf.open("rb") as stream:
        digest = file_digest(stream, "sha256").hexdigest()
    report = dict(
        method="RP.HE — координаты и сетка PDF, значения XLSX и сохранённые результаты формул",
        rows=len(rows),
        pairs=len(numeric),
        unique_codes=len({r["code"] for r in numeric}),
        on_request=len(rows) - len(numeric),
        status=dict(Counter(r["status"] for r in rows)),
        pdf=dict(
            sha256=digest,
            pages=paper["pages"],
            tables=paper["tables"],
            date=paper["date"],
            legend=paper["legend"],
            availability=dict(counts),
            samples=[paper["rows"][i] for i in positions],
        ),
        books=reports,
        code_multiset_equal=True,
        duplicates=repeated,
        differences=differences,
        warnings=[
            {**_position(r), "warnings": r["raw"]["warnings"]} for r in rows if r["raw"]["warnings"]
        ],
        samples=[_position(rows[i]) for i in positions],
        links=dict(Counter(link["kind"] for link in links)),
    )
    return dict(rows=rows, links=links, report=report, date=paper["date"])
