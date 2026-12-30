# app/infrastructure/sources/metallservis/edition.py
"""Сведение московского выпуска. Координаты относятся к свидетельству, не к товару."""

import re
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.domain.catalog import fingerprint
from app.infrastructure.sources.metallservis.books import parse_book
from app.infrastructure.sources.metallservis.facts import extract
from app.infrastructure.sources.metallservis.publication import unpack
from app.settings import Settings

VERSION = "metallservis-msk-1"
# Определяем серию по заголовку внутри книги, даже если изменилось имя файла.
_CATALOGS = {
    "цветной прокат": "cvetmet",
    "инженерные системы": "engineering",
    "качественный прокат": "kachestvst",
    "крепеж": "krepezh",
    "листовой прокат": "listovojprokat",
    "метизы метсырье": "metizy",
    "нержавейка": "nerzhaveika",
    "профнастил": "profnastil",
    "сортовой прокат": "sortovojprokat",
    "трубы": "truby",
}
_UNITS = {"т", "теор.т", "кг", "тыс.шт", "шт", "м", "м2", "км", "уп"}
_HEADERS = {
    "",
    "диаметр",
    "наименование",
    "марка",
    "марка,диаметр",
    "марка,ширина",
    "наим.,диаметр",
    "полка",
    "размер",
    "размеры",
    "размер,марка",
    "тех.хар",
    "хар-ка",
    "ширина",
    "длина",
    "стенка",
    "толщина",
}
_LIMIT = re.compile(r"\(\s*цена\s+от\s+(\d+(?:[.,]\d+)?)\s*т\.?\s*\)$", re.I)
_DEFECT = re.compile(r"\b(?:неконд\w*|брак\w*)", re.I)
_OTHER = re.compile(r"[$€¥]|\b(?:USD|EUR|CNY|тенге|доллар\w*|евро)\b", re.I)


def _number(text: str) -> str:
    """Числовая нормализация только внутри самостоятельной величины."""
    if not re.fullmatch(r"\d+(?:[.,]\d+)?", text):
        return text
    whole, _, part = text.replace(",", ".").partition(".")
    return (whole.lstrip("0") or "0") + ("." + part.rstrip("0") if part.rstrip("0") else "")


def _profile(catalog: str) -> tuple[str, str | None]:
    title = catalog.casefold().replace("ё", "е")
    limit = _LIMIT.search(title)
    threshold = _number(limit[1]) if limit else None
    title = _LIMIT.sub("", title).strip()
    if not title or _OTHER.search(title) or re.search(r"\bцен[аы]\b", title):
        raise ValueError(f"Неизвестны условия каталога {catalog}")
    if title == "сортовой прокат" and not threshold:
        raise ValueError("Не подтверждён порог цены сортового проката")
    return _CATALOGS.get(title, "xls-" + fingerprint(title)[:20]), threshold


def _variants(row: dict):
    address = row["address"]
    start = ("B" if address[0] == "A" else "G") + address[1:]
    if not row["tokens"]:
        yield "", start
        return
    for cell, text in [(start, row["secondary"]), *row["continued"]]:
        for token in text.split(";"):
            if token.strip():
                yield token.strip(), cell


def _variant(series: str, row: dict, token: str, cell: str, threshold: str | None):
    params = extract(series, dict(row, second_address=cell), token)
    label = " · ".join(
        dict.fromkeys(
            " ".join(filter(None, [p["name"], p["value"], p["unit"]]))
            for p in params
            if p["source"] == cell
        )
    )
    if not label and token:
        label = " ".join(filter(None, [row["header"][1], token]))
    roles = sorted(
        {
            (p["name"], _number(p["value"]) if p["source"] == cell else p["value"], p["unit"] or "")
            for p in params
        }
    )
    key = fingerprint(
        [
            "Москва",
            series,
            row["group"].casefold(),
            row["primary"].casefold(),
            row["header"][1].casefold(),
            _number(token),
            roles,
            row["unit"],
            threshold,
        ]
    )
    return "metallservis:" + key, params, label


def _collect(book: dict, info: dict, threshold: str | None, max_rows: int) -> list:
    grouped = {}
    count = 0
    for r in book["rows"]:
        if r["unit"] not in _UNITS or any(
            h.lower().replace(" ", "") not in _HEADERS for h in r["header"]
        ):
            raise ValueError(f"{r['address']} — неизвестная шапка или единица цены")
        if _OTHER.search(r["group"]):
            raise ValueError(f"{r['group_address']} — проверьте валюту")
        for token, cell in _variants(r):
            count += 1
            if count > max_rows:
                raise ValueError("Слишком много исполнений в архиве")
            stable, params, label = _variant(info["key"], r, token, cell, threshold)
            if stable not in grouped:
                grouped[stable] = dict(params=params, label=label, token=token, rows=[], proof=[])
            item = grouped[stable]
            item["rows"].append(r)
            item["proof"].append(
                dict(
                    address=r["address"],
                    price_address=r["price_address"],
                    price=r["price"],
                    second_address=cell,
                    token=token,
                    block=r["block"],
                    group_address=r["group_address"],
                    side=r["side"],
                    page=r["page"],
                )
            )
    info.update(variants=count, items=len(grouped), threshold_t=threshold)
    return [_offer(stable, item, info) for stable, item in grouped.items()]


def _offer(stable: str, item: dict, info: dict) -> dict:
    origin = item["rows"][0]
    unit = origin["unit"]
    params = item["params"]
    prices = sorted(
        {
            Decimal(row["price"])
            for row in item["rows"]
            if row["price"] and Decimal(row["price"]) > 0
        }
    )
    conflict = len(prices) > 1
    amount = prices[0] if len(prices) == 1 else None
    terms = dict(
        metallservis=True,
        region="Москва",
        series=info["key"],
        url=info["url"],
        filename=info["filename"],
        book_time=info["book_time"],
        sheet=origin["sheet"],
        row=int(origin["address"][1:]),
        cell=origin["address"],
        unit=unit,
        label=item["label"],
        variant=item["token"],
        threshold_t=info["threshold_t"],
        prices=[_number(format(n, "f")) for n in prices],
        ambiguous=conflict,
        occurrences=item["proof"],
        defective=bool(_DEFECT.search(origin["display"])),
        check_size=any(p["name"] == "Проверка размера" for p in params),
    )
    price_unit = "шт" if unit == "тыс.шт" else unit
    values = dict(
        name=origin["display"],
        category_path=[info["catalog"], origin["group"]],
        unit=price_unit,
        price_unit=price_unit,
        price_quantity=1000 if unit == "тыс.шт" else 1,
        listed_price=amount,
        price_with_vat=amount,
        currency="RUB",
        vat_mode="included",
        price_flags={"listed_price": "numeric" if amount is not None else "missing"},
    )
    return dict(
        source_key=stable,
        primary=True,
        sheet=origin["sheet"],
        values=values,
        source_details=dict(
            profile="metallservis",
            params=params,
            name=values["name"],
            label=item["label"],
            unit=unit,
            metallservis=terms,
        ),
        raw=dict(
            metallservis=True,
            param=params,
            unit=unit,
            source_terms=terms,
            param_sources={p["name"]: p["source"] for p in params},
            occurrences=item["rows"],
        ),
    )


def read(
    path: Path, meta: dict, previous: dict, settings: Settings, reports: list
) -> SourcePriceList:
    """Все книги проверяются до публикации любого предложения."""
    files = unpack(path.read_bytes(), settings)
    if len(files) > settings.upload_max_sheets:
        raise SourceFormatError("МЕТАЛЛСЕРВИС · превышен лимит листов")
    old = {x["key"]: x for x in previous.get("series", [])}
    found = set()
    rows = []
    cells = physical = total = 0
    for filename, data in sorted(files.items()):
        info = dict(
            filename=filename,
            title=filename,
            key=filename,
            vendor="metallservis",
            url=meta["final_url"],
            status="accepted",
            reason="",
            stamp=meta["stamp"],
            **meta["members"][filename],
        )
        reports.append(info)
        try:
            book = parse_book(filename, data, settings=settings)
            cells += book["cells"]
            physical += book["physical_rows"]
            if cells > settings.upload_max_cells or physical > settings.upload_max_rows:
                raise ValueError("Превышен лимит ячеек или строк сводного архива")
            key, threshold = _profile(book["catalog"])
            if key in found:
                raise ValueError(f"Две книги одного каталога {book['catalog']}")
            found.add(key)
            prior = old.get(key, {})
            info.update(
                key=key,
                title=book["catalog"],
                catalog=book["catalog"],
                book_time=book["stamp"],
                book_time_raw=book["stamp_raw"],
                count=len(book["rows"]),
                headers=book["headers"],
                groups=book["groups"],
                zeroes=sum(
                    r["price"] is not None and not Decimal(r["price"]) for r in book["rows"]
                ),
                continuations=sum(len(r["continued"]) for r in book["rows"]),
                positive=sum(bool(r["price"] and Decimal(r["price"]) > 0) for r in book["rows"]),
            )
            items = _collect(book, info, threshold, settings.upload_max_rows - total)
            total += info["variants"]
            if not info["positive"] or any(
                info[metric] < prior.get(metric, 0) * 0.90
                for metric in ("positive", "items", "count")
            ):
                raise ValueError("Нет цен или сокращение покрытия книги больше 10%")
            if prior.get("sha256") == info["sha256"]:
                info["status"] = "unchanged"
            for item in items:
                item["row"] = len(rows) + 1
                rows.append(item)
        except ValueError as exc:
            info.update(status="error", reason=str(exc))
            raise SourceFormatError(f"МЕТАЛЛСЕРВИС · {filename} · {exc}") from exc
    if missing := (set(_CATALOGS.values()) | set(old)) - found:
        names = [old.get(key, {}).get("filename", key + ".xls") for key in sorted(missing)]
        raise SourceFormatError("МЕТАЛЛСЕРВИС · отсутствуют книги " + ", ".join(names))
    rates = Counter(len(r["raw"]["source_terms"]["prices"]) for r in rows)
    counts = dict(
        product_rows=len(rows),
        unique_items=len(rows),
        priced_rows=rates[1],
        no_price=rates[0],
        multiple=len(rows) - rates[1] - rates[0],
        tariff_count=sum(n * k for n, k in rates.items()),
        errors=0,
        file_format="zip",
        variants=total,
        physical_rows=physical,
        source_rows=sum(r["count"] for r in reports),
        zeroes=sum(r["zeroes"] for r in reports),
        fact_count=sum(len(r["raw"]["param"]) for r in rows),
    )
    return SourcePriceList(date.fromisoformat(meta["stamp"]), rows, [], counts, [], VERSION)
