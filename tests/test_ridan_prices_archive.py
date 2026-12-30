# tests/test_ridan_prices_archive.py
"""Сведение оригинальных документов Ридан и разрешение их тарифов в спецификации."""

import json
from decimal import Decimal
from hashlib import file_digest
from pathlib import Path

import pytest
from openpyxl import load_workbook

from app.domain.specification_article_matching import article, exact_match
from app.domain.specification_onec import compact, enrich
from app.domain.specification_review import initial, make_registry, merge_document
from app.infrastructure.database.catalog import CurrentPrices, quote
from app.infrastructure.database.imports import price_record
from app.infrastructure.sources.ridan import cold, merge, publication, special, thermal
from app.infrastructure.specification_io import export
from tests.test_ldrf_prices import document
from tests.test_ridan_prices import SNAPSHOT
from tests.test_specification_commercial import DAY, seller
from tests.test_specification_pricing import query

ROOT = Path("examples/ridan")
SPECIAL = {"commercial", "cottage", "rf", "floor_heat", "pumps", "ic", "kits"}


def _documents():
    manifest = ROOT / "controls/manifest.json"
    if not manifest.exists():
        pytest.skip("Не заданы архивы Ридан для сквозной проверки расчётов")
    files = {}
    paths = {}
    for item in json.loads(manifest.read_text(encoding="utf-8-sig"))["files"]:
        key = item["key"]
        path = ROOT / item["url"].rsplit("/", 1)[1]
        if not path.is_file():
            pytest.skip(f"Нет исходного документа Ридан {path.name}")
        with path.open("rb") as stream:
            digest = file_digest(stream, "sha256").hexdigest()
        assert digest == item["sha256"]
        paths[key] = path
        files[key] = dict(
            key=key,
            title=item["description"],
            section=item["description"],
            section_id=str(item["group_id"]),
            url=item["url"],
            final_url=item["url"],
            filename=path.name,
            sha256=digest,
            format=path.suffix[1:],
            size=path.stat().st_size,
        )
    # Из реестра берём только ссылки и контрольные суммы. Все факты читают штатные парсеры.
    documents = {
        "thermal": thermal.parse(paths["thermal_pdf"], publication.books(paths["thermal_zip"]))
    }
    for key, path in paths.items():
        if key not in {"thermal_pdf", "thermal_zip"}:
            parser = special if key in SPECIAL else cold
            documents[key] = parser.parse(key, path)
    active = {}
    for key, doc in documents.items():
        # Даты подписей ссылок для книг, не содержащих самостоятельной даты на листе.
        stamp = doc["date"] or {
            "rf": "2026-06-24",
            "cottage": "2026-09-14",
            "pumps": "2026-05-19",
        }.get(key)
        members = ("thermal_pdf", "thermal_zip") if key == "thermal" else (key,)
        active[key] = dict(stamp=stamp, files={k: dict(files[k], stamp=stamp) for k in members})
    return documents, active


@pytest.fixture(scope="module")
def published():
    docs, active = _documents()
    return list(merge.build(docs, active).rows)


def _rows(published, code):
    return [r for r in published if r["raw"]["source_terms"]["code"] == code]


def test_mpn_lookup_uses_the_product_not_its_compatibility(published):
    for code, title in [
        ("013G9001R", "Термостатический элемент"),
        ("141R3505", "Компрессор"),
        ("061F6170R", "Реле давления"),
        ("003L8152R3", "Импульсная трубка"),
    ]:
        rows = _rows(published, code)
        cards = {str(i): row["values"] for i, row in enumerate(rows)}
        assert cards and all(card.get("mpn") == code for card in cards.values())
        hits = {article(code): list(cards)}
        matched = exact_match(query(title, code, "Ридан"), hits, cards)
        if code == "141R3505":
            assert {c["model"] for c in cards.values()} == {"RCH18N4LC5CA", "RCH22N4LC5CA"}
            assert matched is None
        else:
            assert matched == "0" and len(rows) == 1
    [short] = _rows(published, "003L8152R")
    assert "1 м" in short["values"]["name"]
    assert "1,2 м" in _rows(published, "003L8152R3")[0]["values"]["name"]


async def _candidate(published, code):
    [row] = _rows(published, code)
    values = row["values"]
    record = price_record(values, "price_list")
    terms = row["raw"]["source_terms"]
    item = seller(
        "Ридан",
        product_id="a",
        source_id="ridan",
        source_kind="xlsx",
        source_adapter="ridan",
        can_refresh=True,
        supplier_article=code,
        mpn_raw=values.get("mpn"),
        sku=code,
        original_name=values["name"],
        card_model=values.get("model"),
        source_terms=terms,
        undated_price=False,
        catalog_seen=DAY,
        **record,
    )
    return await CurrentPrices(None, SNAPSHOT).current(item)


async def test_real_commercial_reference_to_excel_and_mapper(published, tmp_path):
    item = await _candidate(published, "061F6170R")
    tariff = quote(item)
    assert tariff["amount"] == Decimal("3214.03") and tariff["currency"] == "RUB"
    assert tariff["valuation"]["coefficient"] == "1.05"
    assert item["source_terms"]["pack"] == "10"
    assert document(item, budget=False)["items"][0]["pricing"]["total"] is None
    doc = document(item)
    saved = merge_document(doc, make_registry(doc, [2]), initial())
    result = compact(enrich(saved))["items"][0]["pricing"]
    assert result["total"] == "6428.06" and result["status"] == "reference"
    assert not result["order_allowed"] and result["discount_percent"] is None
    assert result["source_url"].startswith("https://ridan.ru/")
    target = tmp_path / "result.xlsx"
    export(tmp_path / "input.json", saved, [2], target)
    book = load_workbook(target)
    try:
        assert book.active["I2"].value == 3214.03
        note = book.active["I2"].comment.text
        assert all(
            t in note
            for t in (
                "Ридан",
                "061F6170R",
                "B31",
                "MP_ACB",
                "30.6098 у.е.",
                "1.05",
                "упаковке — 10",
            )
        )
    finally:
        book.close()


async def test_keep_local_evidence_when_units_or_currency_unknown(published):
    for code, amount, symbol in [
        ("013G9001R", "27.93", "у.е."),
        ("009D0023R", "339.51", "у.е."),
        ("21RT0812R", "1430", "RUB"),
        ("088U0702R", "14428.452", "RUB"),
    ]:
        item = await _candidate(published, code)
        price = quote(item)
        assert price["currency"] == symbol and not price.get("valuation")
        if amount:
            assert price["amount"] == Decimal(amount)
        assert document(item)["items"][0]["pricing"]["total"] is None
    for code in ("082X8520R", "088U0822R"):
        item = await _candidate(published, code)
        assert quote(item)["amount"] is None
        assert document(item)["items"][0]["pricing"]["total"] is None
