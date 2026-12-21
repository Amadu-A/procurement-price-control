# tests/test_fiztech_thermometers.py
"""Сверка с контрольной матрицей и мутации копий текстового слоя в памяти."""

import csv
import hashlib
from collections import Counter
from decimal import Decimal
from pathlib import Path

import pdfplumber
import pytest

from app.domain.fiztech_pricing import evaluate, requested
from app.infrastructure.sources.fiztech.parser import edition, parse_pdf
from app.infrastructure.sources.fiztech.thermometers import (
    _bounds,
    _price,
    _scale,
    _variant,
    parse,
)
from tests.test_fiztech_pricing import _offer, check_pipeline

_SHA = "d9c698e6a510b02be77902b4cc3f1959d8b69ac8d58331502fed674a8962fe4f"


@pytest.fixture(scope="module")
def doc():
    files = [Path(".tmp/temp/fiztech/thermometers.pdf"), *Path("examples").glob("*.pdf")]
    for path in files:
        if path.is_file():
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != _SHA:
                    continue
            with pdfplumber.open(path) as pdf:
                yield pdf
            return
    pytest.skip("Отсутствует контрольный оригинал термометров Физтех за сентябрь 2026 г.")


def test_matrix_control(doc):
    reference = Path("examples/Fiztech_thermometers_672.csv")
    if not reference.is_file():
        pytest.skip("Нужна контрольная матрица термометров")
    with reference.open(encoding="utf-8-sig") as src:
        header, *expected = csv.reader(src, delimiter=";")
    actual, keys, status = [], set(), Counter()
    for page in doc.pages[5:13]:
        for row in parse(page):
            data = [str(row["thermo"][name]) for name in header[1:-1]]
            actual.append([str(page.page_number), *data, row["price"]])
            keys.add(tuple(sorted(row["identity"].items())))
            status[row["status"]] += 1
        assert page.fiztech_audit["numeric"] == 48
    assert len(keys) == len(actual) == 672
    assert status == {"direct": 384, "calculated": 288}
    assert sorted(actual) == sorted(expected)
    assert sum(Decimal(item[-1]) for item in actual) == 3053920


def test_special_tables_and_references(doc):
    plain = parse(doc.pages[4])
    assert [r["price"] for r in plain[:3]] == ["540", "600", "880"]
    assert plain[0]["thermo"]["scale_min_c"] == 100
    assert plain[0]["thermo"]["scale_max_c"] == 250
    valid = requested("ТБф-120 IP54 Ø63 U46 ОШ 0…100 °C")
    admissible = evaluate(valid, plain[0]["thermo"])
    assert not admissible.conflict and not admissible.unknown
    assert evaluate(dict(valid, scale="0…80"), plain[0]["thermo"]).conflict
    assert plain[0]["thermo"]["length_min_mm"] == 46
    assert plain[1]["thermo"]["length_min_mm"] == 64
    assert doc.pages[4].fiztech_audit["dashes"] == 9
    for row in plain:
        assert row["features"]["Материал гильзы"] == "латунь"
        assert row["features"]["Класс точности"] == (
            "2,5" if row["thermo"]["diameter_mm"] == 63 else "1,5"
        )
    for row in parse(doc.pages[6]):
        opts = row["thermo"]
        assert opts["pms_add_rub"] == "1500" and opts["pms_max_c"] == 250
        assert opts["thread_add_rub"] == "750" and opts["thread_min_mm"] == 100
        assert opts["class_add_rub"] == opts["diameter_add_rub"] == "375"
        assert opts["discount_on_markup"] is False
        assert opts["length_label"] == "U гильзы, мм"
        assert (
            "от опорной поверхности" in opts["length_note"]
            and "резьбовое присоединение" in opts["length_note"]
        )
        assert "21" in row["warning"] and opts["scale_page"] == 15
        assert row["features"]["Виброзащита"] == "N2"
        assert row["features"]["Класс точности"] == "1,5"
        assert row["features"]["Диаметр штока (доступные варианты)"] == "6, 8, 10 мм"
    surface, *liquid = parse(doc.pages[13])
    assert surface["model"] == "ТБф-120Н" and surface["price"] == "370"
    assert "stem" not in surface["identity"]
    assert {r["model"]: r["price"] for r in liquid if r["thermo"]["length_min_mm"] == 64} == {
        "ТЖф-111": "2100",
        "ТЖф-112": "2100",
        "ТЖф-121": "2907",
        "ТЖф-122": "2907",
    }
    assert len(liquid) == 24 and len({r["bbox"] for r in liquid}) == 12
    assert parse(doc.pages[14]) == []
    scales = doc.pages[14].fiztech_audit["scales"]
    assert any(
        s["indication"] == "0…200" and s["divisions_and_step"]["1,5"] == "40/5" for s in scales
    )
    for page in doc.pages[:4] + doc.pages[15:]:
        assert parse(page) == []


async def test_real_matrix_in_pricing(doc, tmp_path, settings):
    source = dict(code="fiztech-thermometers", document_sha256=_SHA)
    parsed = parse_pdf(Path(doc.stream.name), source, lambda *_: None, settings)
    assert parsed.counts["edition"] == "2026-09"
    assert parsed.counts["pages"] == 19 and parsed.counts["repeats"] == 0
    assert parsed.counts["priced_rows"] == 750 and not parsed.issues
    records = {}
    for row in parsed.rows:
        terms = row["raw"]["source_terms"]
        data = terms["thermo"]
        if (
            data["model"] == "ТБф-220"
            and data["ip"] == "IP65"
            and data["diameter_mm"] == 100
            and data["length_min_mm"] == 64
        ):
            stem = data["stem"]
            records[stem] = [
                dict(
                    _offer(stem, row["values"]["retail_price"]),
                    source_terms=terms,
                    price_without_vat=Decimal(row["values"]["price_without_vat"]),
                    original_name=row["values"]["name"],
                )
            ]
    for length, limit in [(500, "≥8"), (950, "≥8"), (1000, "10"), (1500, "10")]:
        verdict = evaluate(
            requested(f"ТБф-220 IP65 Ø100 U{length} РШ"), records["РШ"][0]["source_terms"]["thermo"]
        )
        assert f"термобаллон {limit} мм" in verdict.conflict
    await check_pipeline(tmp_path, settings, records)


def _copy(page, *edits):
    clone = page.filter(lambda obj: True)
    changed = {}
    for original, replacement in edits:
        chars = page.search(original, regex=False)[0]["chars"]
        letters = replacement.replace(" ", "")
        for char, new in zip(chars, letters.ljust(len(chars)), strict=True):
            changed[id(char)] = new
    clone.objects["char"] = [dict(c, text=changed.get(id(c), c["text"])) for c in page.chars]
    return clone


def test_cover_month_and_hidden_text(doc):
    cover = doc.pages[-1]
    assert edition(cover) == "2026-09"
    assert edition(_copy(cover, ("2026", "2027"))) == "2027-09"
    # После удаления видимой даты скрытый «Январь 2025» не становится текущим.
    with pytest.raises(ValueError, match="видимая редакция"):
        edition(_copy(cover, ("2026", "")))


def test_changed_page_columns_price_footnote(doc):
    page = doc.pages[6]
    orig = parse(page)
    moved = _copy(page)
    moved.page_number = 90
    head, body = moved.find_tables()
    first, second = head.rows[-1].cells[2:4]
    for c in moved.chars:
        if not (first[1] <= c["top"] and c["bottom"] <= body.bbox[3]):
            continue
        if first[0] <= c["x0"] < second[2]:
            delta = second[0] - first[0] if c["x0"] < second[0] else first[0] - second[0]
            c["x0"] += delta
            c["x1"] += delta
    assert {r["name"]: r["price"] for r in parse(moved)} == {r["name"]: r["price"] for r in orig}
    altered = parse(_copy(page, ("2300", "2301"), ("1500 руб", "1600 руб")))
    assert orig[1]["identity"] == altered[1]["identity"]
    assert altered[1]["price"] == "2301" and altered[1]["thermo"]["pms_add_rub"] == "1600"
    empty = _copy(page, ("2300", ""))
    assert len(parse(empty)) == 47 and empty.fiztech_audit["missing"] == 1
    changed = parse(_copy(doc.pages[7], ("900 руб", "901 руб")))
    assert changed[0]["price"] == "1570" and changed[3]["price"] == "2471"


@pytest.mark.parametrize(
    "number, text, replacement",
    [
        (7, "ОШ", ""),
        (7, "ОШ", "ПШ"),
        (7, "цена без НДС", "неизвестно"),
        (8, "900 руб", "по дог."),
        (14, "d.63", "xxxx"),
        (14, "ТЖф-111", "ТЖф-000"),
    ],
)
def test_broken_bindings(doc, number, text, replacement):
    with pytest.raises(ValueError):
        parse(_copy(doc.pages[number - 1], (text, replacement)))


def test_local_notes_and_price_kinds():
    assert _bounds("64 [1]", {"1": "местное"}) == (64, 64, "местное")
    assert _bounds("67-100", {}) == (67, 100, "")
    assert _scale("ОШ ≥100, РШ ≥160", "РШ")["scale_min_c"] == 160
    with pytest.raises(ValueError):
        _bounds("64 [1]", {})
    audit = Counter()
    for raw in ("", "—", "по запросу", "3800"):
        _price(raw, audit)
    assert audit == dict(missing=1, dashes=1, requests=1, numeric=1)
    with pytest.raises(ValueError):
        _price("abc", audit)


def test_direct_headers_take_priority_over_formula():
    models = ["ТБф-221", "ТБф-224"]
    headers = [["цена без НДС", m, s] for m in models for s in ("ОШ", "РШ", "УШ")] + [["ваша цена"]]
    result = _variant("", models, "IP65", {"Стоимость ТБф": "старая формула"}, headers)
    assert len(result) == 6 and all(not extra and not formula for *_, extra, formula in result)
    with pytest.raises(ValueError):
        _variant("", models, "IP65", {}, headers[1:])
