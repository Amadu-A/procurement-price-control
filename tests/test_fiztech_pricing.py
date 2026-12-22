# tests/test_fiztech_pricing.py
"""Исполнения ФИЗТЕХ в общем расчёте, меню согласования, Excel и проекции 1С."""

import json
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from openpyxl import load_workbook
from sqlalchemy.dialects import postgresql

from app.application.specification_name_matching import SpecificationNames
from app.application.specification_pricing import SpecificationPricing
from app.domain.fiztech_pricing import evaluate, requested
from app.domain.specification_onec import compact
from app.domain.specification_prices import price_offer
from app.domain.specification_quantities import PriceUnavailable
from app.domain.specification_recalculation import propose, recalculate
from app.infrastructure.database.specification import SpecificationCatalog
from app.infrastructure.specification_io import SpecificationDocuments, read_json
from app.infrastructure.storage import Storage
from tests.test_specification_pricing import offer, price_rule

_DATA = dict(
    model="ТБф-220",
    ip="IP65",
    diameter_mm=100,
    axis="U",
    length_min_mm=64,
    length_max_mm=64,
    stem="РШ",
    standard_lengths=[64],
    pms_add_rub="1500",
    pms_max_c=250,
    class_add_rub="375",
    diameter_add_rub="375",
    accuracy="1.5",
    optional_accuracy="1",
    probe_options=[6, 8, 10],
    optional_probe_mm=10,
    thread_add_rub="750",
    thread_min_mm=100,
    thread_options=["G3/4"],
    base_threads=["М20х1,5"],
    package="без гильзы",
)
_LABEL = "ТБф-220 IP65 Ø100 U64"
_CONTEXT = dict(
    tax_comparison_mode="without_vat", comparison_currency="RUB", date=date(2026, 12, 21)
)


def _offer(stem, price):
    return offer(
        supplier_name="ФИЗТЕХ",
        offer_id=stem,
        product_id=stem,
        retail_price=Decimal(price),
        vat_mode="excluded",
        source_terms={"thermo": dict(_DATA, stem=stem)},
        original_name=f"Термометр {_LABEL} {stem}",
        card_model=_DATA["model"],
    )


def test_verbal_and_partial_descriptions():
    exact = requested(_LABEL + " РШ")
    assert exact == dict(
        model="ТБф-220", ip="IP65", diameter_mm=100, axis="U", length_mm=64, stem="РШ"
    )
    assert (
        requested(
            "Термометр тбф‑220 IP65 с радиальным штоком, диаметр корпуса 100 мм, монтажная длина U64 мм"
        )
        == exact
    )
    assert requested("ТБф-220Н")["model"] != "ТБф-220"
    assert requested("ТБф-220А IP65") is None
    assert requested("Манометр IP65 Ø100 РШ") is None
    assert requested("Гильза для термометра ТБф-220 IP65 Ø100 U64 РШ") is None
    assert evaluate(requested(_LABEL + " РШ ОШ"), _DATA).conflict
    assert evaluate(requested(_LABEL + " РШ L64"), _DATA).conflict
    assert evaluate(requested(_LABEL), _DATA).unknown
    assert evaluate(requested(_LABEL + " РШ ГЗ-РТ"), _DATA).conflict
    words = requested(
        "Термометр биметаллический ФИЗТЕХ IP65 с радиальным штоком, диаметр корпуса 100 мм, монтажная длина 64 мм"
    )
    assert "model" not in words
    assert not evaluate(words, _DATA).unknown and not evaluate(words, _DATA).conflict
    assert requested("ТБф-220 IP65 Ø100 U64 РШ диапазон измерений 0…100 °C") == exact


def test_closed_length_intervals_and_scale_notes():
    item = dict(_DATA, length_min_mm=67, length_max_mm=100, standard_lengths=[67, 100])
    for n in (67, 100):
        v = evaluate(requested(f"ТБф-220 IP65 Ø100 U{n} РШ"), item)
        assert not v.unknown and not v.conflict
    assert evaluate(requested("ТБф-220 IP65 Ø100 U88 РШ"), item).unknown
    for n in (101, 105, 475, 500, 950, 1500):
        assert evaluate(requested(f"ТБф-220 IP65 Ø100 U{n} РШ"), item).conflict
    full = _LABEL + " РШ"
    restricted = dict(_DATA, scale_min_c=160)
    assert evaluate(requested(full + " 0…100 °C"), restricted).conflict
    assert evaluate(requested(full), restricted).unknown
    assert not evaluate(requested(full + " 0…160 °C"), restricted).conflict
    assert evaluate(requested(full + " G3/4"), _DATA).conflict
    assert evaluate(requested("ТБф-220 IP65 Ø100 U100 РШ G3/4"), item).blocked
    confirmed = evaluate(requested("ТБф-220 IP65 Ø100 U100 РШ G3/4, отдельная гильза U100"), item)
    assert sum(confirmed.additions.values()) == 750


@pytest.mark.parametrize(
    "option,price",
    [
        ("", "2300.00"),
        (" с ПМС-300 0–200 °C", "3800.00"),
        (" кт. 1,0", "2675.00"),
        (" диаметр штока 10 мм", "2675.00"),
        (" М20*1,5", "2300.00"),
    ],
)
def test_configured_price_is_not_discounted(option, price):
    candidate = _offer("РШ", 2300)
    row = dict(name=_LABEL + " РШ" + option, quantity=Decimal(2), unit="шт")
    result = price_offer(row, candidate, [price_rule()], _CONTEXT)
    assert result["purchase_price"] == result["retail_price"] == price
    assert result["vat_basis"] == "without_vat" and result["vat_rate"] is None
    assert candidate["retail_price"] == 2300
    assert not result["discount_rule_ids"]
    if price == "3800.00":
        assert "ПМС-300" in result["warnings"][0]


@pytest.mark.parametrize("option", ["ПМС-300", "ПМС-300 0…300 °С", "кт.1,0 *10"])
def test_unconfirmed_or_prohibited_options_have_no_final_tariff(option):
    row = dict(name=f"{_LABEL} РШ {option}", quantity=Decimal(1), unit="шт")
    with pytest.raises(PriceUnavailable):
        price_offer(row, _offer("РШ", 2300), [price_rule()], _CONTEXT)


async def test_common_path_and_projection(tmp_path, settings):
    offers = {s: [_offer(s, amount)] for s, amount in [("РШ", 2300), ("ОШ", 2500), ("УШ", 3900)]}
    await check_pipeline(tmp_path, settings, offers)


async def test_catalog_groups_lengths_without_repeating_the_sql():
    engine = MagicMock()
    conn = engine.connect.return_value.__aenter__.return_value
    response = MagicMock()
    response.mappings.return_value = [dict(group_id=0, thermo=_DATA)]
    conn.execute = AsyncMock(return_value=response)
    catalog = SpecificationCatalog(engine, None)
    found = await catalog.thermometers(
        {
            "1": requested("ТБф-220 IP65 Ø100 U64 РШ"),
            "2": requested("ТБф-220 IP65 Ø100 U100 РШ ПМС-300"),
            "3": requested("ТБф-220 IP65 Ø100 U100 ОШ"),
        }
    )
    assert found["1"] == found["2"] and found["3"] == []
    conn.execute.assert_awaited_once()
    stmt = conn.execute.await_args.args[0]
    compiled = stmt.compile(dialect=postgresql.dialect())
    assert str(compiled).count("UNION ALL") == 1
    assert "fiztech-thermometers" in compiled.params.values()


async def check_pipeline(tmp_path, settings, offers):
    docs = SpecificationDocuments(Storage(tmp_path), settings)
    labels = [
        _LABEL + " РШ",
        _LABEL + " ОШ",
        _LABEL + " УШ",
        _LABEL,
        _LABEL + " РШ шкала 0–200 °C, заполнение ПМС-300",
        _LABEL + " РШ шкала 0–300 °C, заполнение ПМС-300",
        _LABEL + " РШ ПМС-300",
        _LABEL + " РШ",
    ]
    doc = dict(items=[dict(Caption=name, Quantity=1, Units="шт") for name in labels])
    doc["items"].append(
        dict(
            Caption="Термометр с радиальным штоком, IP65. Диаметр корпуса 100 мм",
            Article="ТБф-220",
            Note="Монтажная длина U64 мм",
            Quantity=1,
            Units="шт",
        )
    )
    ident = uuid4()
    await docs.prepare(ident, "test.json", json.dumps(doc).encode())
    catalog = AsyncMock()
    records = [
        dict(**o, thermo=o["source_terms"]["thermo"]) for group in offers.values() for o in group
    ]
    catalog.thermometers.side_effect = lambda queries: {k: records for k in queries}
    catalog.commercial.return_value = offers, {}
    catalog.export_products.return_value = {
        (s, s): dict(product_name=group[0]["original_name"]) for s, group in offers.items()
    }
    jobs = AsyncMock()
    catalog.additional_candidates.return_value = {}
    catalog.articles.return_value = {}
    vectors = AsyncMock()
    vectors.current.return_value = (None, False)
    names = SpecificationNames(None, vectors, catalog, settings)
    service = SpecificationPricing(docs, catalog, names, vectors, jobs, settings)
    job = dict(
        id=ident,
        filename="test.json",
        lease_token=uuid4(),
        parameters=dict(
            articles=True,
            names=True,
            budget=True,
            refresh=False,
            comparison_currency="RUB",
            tax_comparison_mode="without_vat",
        ),
    )
    await service.execute(job)
    catalog.additional_candidates.assert_awaited()
    assert "тбф-220" in catalog.articles.await_args.args[0]
    assert jobs.finish.await_args.args[1]["caption_calls"] == 0
    target = docs.folder(ident) / str(job["lease_token"])
    result = read_json(target / "result.json")
    prices = [item["pricing"] for item in compact(result)["items"]]
    assert [p["purchase_price"] for p in prices] == [
        "2300.00",
        "2500.00",
        "3900.00",
        None,
        "3800.00",
        None,
        None,
        "2300.00",
        "2300.00",
    ]
    assert {
        f["source"] for f in result["items"][-1]["characteristic_extraction"]["characteristics"]
    } == {"Caption", "Article", "Note"}
    assert len(prices[3]["offers"]) == 3 and all(c["manual_only"] for c in prices[3]["offers"])
    assert prices[5]["offers"] == []
    assert all(p["match_status"] != "exact" for p in (prices[3], prices[5], prices[6]))
    book = load_workbook(target / "result.xlsx")
    assert {2300, 2500, 3800, 3900} <= {cell.value for row in book.active.rows for cell in row}
    assert any("ПМС-300" in c.comment.text for c in book.active["I"] if c.comment)
    book.close()
    choices = read_json(target / "choices.json")
    review = read_json(target / "review.json")
    manual = dict(action="select", row_id="3", offer_id="УШ")
    selected, _ = propose(choices, review, manual)
    recalculate(choices, review, selected, manual, offers, {}, _CONTEXT)
    picked = selected["updates"]["3"]["price"]
    assert picked["purchase_price"] == "3900.00" and not picked["order_allowed"]
    approve = dict(action="approve")
    draft, _ = propose(choices, review, approve)
    _, deltas = recalculate(choices, review, draft, approve, offers, {}, _CONTEXT)
    assert not deltas
    offers["РШ"][0]["source_terms"]["thermo"]["pms_add_rub"] = "1600"
    _, deltas = recalculate(choices, review, draft, approve, offers, {}, _CONTEXT)
    assert [d["row_id"] for d in deltas] == ["4"]
    assert deltas[0]["fields"]["purchase_price"] == ["3800.00", "3900.00"]
