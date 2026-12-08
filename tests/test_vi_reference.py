# tests/test_vi_reference.py
"""Независимая построчная сверка расширенного парсера на оригинальном прайсе."""

import hashlib
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path
from time import perf_counter

import pytest
from openpyxl import load_workbook

from app.application.supplier_profiles import VI_PROFILE
from app.infrastructure.sources.generic import GenericParser
from app.presentation.schemas import SourceConfig

BOOK = Path("examples/vi-ru.xlsx")
SHA = "276761d6aba39cab473ef7cf8274e9ed7aae0f5e910d3974378d7cef0f0b0629"


def number(value):
    return format(Decimal(str(value)).normalize(), "f")


def expected_items(book):
    """Читает A–H и L напрямую, как они расположены в контрольном файле."""
    for sheet in list(book)[:4]:
        for n, row in enumerate(sheet.iter_rows(min_row=10, max_col=12, values_only=True), 10):
            cat, sub, brand, code, name, price, stock, days, *_ = row
            if code is None and name is None:
                assert cat and not brand and price is None
                yield None
            else:
                assert code and name
                yield [
                    sheet.title,
                    n,
                    str(code),
                    name.strip(),
                    ((number(brand) if isinstance(brand, (float, int)) else str(brand)).strip()),
                    cat.strip(),
                    sub.strip(),
                    number(price),
                    str(stock),
                    str(days),
                    row[11],
                ]


@pytest.mark.skipif(
    not BOOK.is_file(), reason="Отсутствует исходная коммерческая книга ВсеИнструменты.ру"
)
def test_entire_vi_book(settings):
    with BOOK.open("rb") as f:
        assert hashlib.file_digest(f, "sha256").hexdigest() == SHA
    start = perf_counter()
    profile = SourceConfig.model_validate(VI_PROFILE).model_dump(exclude_unset=True)
    parsed = GenericParser(settings).parse_configured(BOOK, profile, lambda *_: None)
    parse_seconds = perf_counter() - start
    assert str(parsed.price_date) == "2026-12-08"
    assert parsed.counts["price_region"] == "Москва" and "публичной офертой" in " ".join(
        parsed.counts["commercial_notes"]
    )
    source = load_workbook(BOOK, read_only=True, keep_links=False)
    fields = [
        "sheet",
        "row",
        "item_code",
        "name",
        "brand",
        "category",
        "subcategory",
        "price",
        "stock",
        "lead_time",
        "url",
    ]
    target = BOOK.with_name("vi-ru_expected.json")
    brands, paths, codes = set(), set(), set()
    totals = Counter()
    sheets = Counter()
    data = iter(parsed.rows)
    differences = []
    try:
        with target.open("w", encoding="utf8") as out:
            out.write("[\n")
            for expected in expected_items(source):
                if expected is None:
                    totals["category_headers"] += 1
                    continue
                sheet, n, code, name, brand, cat, sub, price, stock, days, url = expected
                if totals["products"]:
                    out.write(",\n")
                json.dump(dict(zip(fields, expected, strict=True)), out, ensure_ascii=False)
                totals["products"] += 1
                sheets[sheet] += 1
                brands.add(brand)
                paths.add((cat, sub))
                assert code not in codes
                codes.add(code)
                item = next(data, None)
                if item is None:
                    totals["missing"] += 1
                    continue
                v = item["values"]
                actual = [
                    item["sheet"],
                    item["row"],
                    item["source_key"],
                    v["name"],
                    v["brand"],
                    *v["category_path"],
                    number(v["listed_price"]),
                    str(item["raw"]["available_quantity"]),
                    str(item["raw"]["lead_time_days"]),
                    v["info_url"],
                ]
                if expected != actual:
                    totals["mismatches"] += 1
                    if len(differences) < 6:
                        differences.append(
                            (
                                n,
                                sheet,
                                code,
                                [
                                    f
                                    for f, a, b in zip(fields, actual, expected, strict=False)
                                    if a != b
                                ],
                            )
                        )
                assert v.get("article") is None and v.get("mpn") is None and v.get("unit") is None
                assert v["currency"] == "RUB" and v["vat_mode"] == "unknown"
                assert v.get("available_quantity") == (stock if stock.isdigit() else None)
                assert v.get("lead_time_days") == (int(days) if days.isdigit() else None)
                assert item["primary"] and item["raw"]["item_code"] == code
                totals["links"] += bool(url and actual[-1] == url)
                totals["positive_prices"] += Decimal(price) > 0
                totals["stock_known" if stock.isdigit() else stock] += 1
                totals["lead_" + days] += 1
            out.write("\n]\n")
    finally:
        source.close()
    totals["extra"] = sum(1 for _ in data)
    result = {
        "sha256": SHA,
        "date": str(parsed.price_date),
        "parse_seconds": round(parse_seconds, 3),
        "products_by_sheet": dict(sheets),
        "unique_codes": len(codes),
        "brands": len(brands),
        "paths": len(paths),
        "top_categories": len({p[0] for p in paths}),
        "totals": dict(totals),
        "mismatches": totals["mismatches"],
        "errors": differences,
    }
    report = Path(".tmp/reports/vi-reference.json")
    report.parent.mkdir(exist_ok=True, parents=True)
    report.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
    assert totals["missing"] == totals["extra"] == totals["mismatches"] == 0, result
    assert list(sheets.values()) == [38518, 40492, 22193, 13674]
    assert totals["positive_prices"] == totals["links"] == len(codes) == 114877
    assert (len(brands), len(paths), result["top_categories"], totals["category_headers"]) == (
        4564,
        231,
        17,
        248,
    )
    assert (totals["> 10"], totals["stock_known"], totals["Под заказ"]) == (69623, 43915, 1339)
    assert (totals["lead_1"], totals["lead_Уточнить у менеджера"]) == (113538, 1339)
