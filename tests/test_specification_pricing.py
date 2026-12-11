# tests/test_specification_pricing.py
"""Форматы спецификаций, контроль несовместимых изделий и коммерческих условий."""

import json
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from openpyxl import load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import PatternFill

from app.application.specification_name_matching import SpecificationNames, validate_features
from app.domain.specification_article_matching import article, exact_match
from app.domain.specification_characteristic_matching import name_match
from app.domain.specification_prices import choose_price
from app.infrastructure.specification_io import export, inspect_file, template


def query(name, code="", brand=""):
    return dict(row_id=0, name=name, brand=brand, article=code, note="", unit="шт.", quantity="2")


@pytest.mark.parametrize(
    ("query_name", "good", "bad", "kind", "attributes"),
    [
        (
            "Кабель КММ 4х0,35",
            "Кабель КММ 4x0.35",
            "Кабель КММ 2х0,35",
            "кабель",
            ["КММ", "4х0,35"],
        ),
        (
            "Фланец Ду200 Ру25",
            "Фланец DN 200 PN25",
            "Фланец Ду200 Ру16",
            "фланец",
            ["Ду200", "Ру25"],
        ),
        ("Болт М20х80", "Болт M20×80", "Болт М20х60", "болт", ["М20х80"]),
        ("Труба 20 мм", "Труба 20мм", "Труба 200 мм", "труба", ["20 мм"]),
        (
            "Фланец плоский Ст.20",
            "Фланец плоский Ст 20",
            "Фланец воротниковый Ст.20",
            "фланец",
            ["плоский", "Ст.20"],
        ),
        ("Фланец Ду20", "Фланец DN20", "Фланец Ду200", "фланец", ["Ду20"]),
    ],
)
def test_name_candidates(query_name, good, bad, kind, attributes):
    assert name_match(
        query(query_name),
        {"product_type": kind, "characteristics": attributes},
        [("b", 0.99), ("a", 0.75)],
        {"a": {"name": good}, "b": {"name": bad}},
    ) == ("a", 0.75)
    assert not name_match(
        query(query_name),
        {"product_type": kind, "characteristics": []},
        [("b", 1)],
        {"b": {"name": bad}},
    )


def test_exact_and_conflicts():
    cards = {
        "a": {"name": "Адаптер АПД-03", "brand": "Завод"},
        "b": {"name": "Адаптер АПД-03", "brand": "Другой"},
    }
    hits = {"00042/ab": ["a", "b"], "апд-03": ["a"]}
    assert article(" ０００42/AB ") == "00042/ab"
    assert exact_match(query("Адаптер", "00042/AB", "Завод"), hits, cards) == "a"
    assert not exact_match(query("Адаптер", "42/AB"), hits, cards)
    assert not exact_match(query("Адаптер", "00042/AB"), hits, cards)
    assert not exact_match(query("Кабель", "00042/AB", "Завод"), hits, cards)
    assert exact_match(query("Адаптер АПД-03"), hits, cards) == "a"
    assert not exact_match(query("Адаптер АПД-030"), hits, cards)
    assert not exact_match(query("Адаптер для АПД-03"), hits, cards)


def feature(i):
    return dict(
        row_id=i,
        characteristics=[
            dict(name="Тип изделия", value="Фланец", unit=None, evidence="Фланец"),
            dict(name="Условный проход", value="20", unit=None, evidence="Ду20"),
        ],
    )


@pytest.mark.parametrize("size", [10, 25, 50, 100, 200])
async def test_vlm_adaptive(size):
    data = [query("Фланец Ду20 специальной серии") | {"row_id": i} for i in range(size)]
    assert not validate_features({"items": [feature(0), feature(0), feature(size)]}, data)
    calls = []

    async def model(batch):
        ids = [r["row_id"] for r in batch]
        calls.append(ids)
        values = [feature(i) for i in ids]
        if len(calls) == 1:
            values[-1]["characteristics"] = ["Ду250"]
            values = values[1:]
        return {
            "finish": "length" if len(calls) == 2 else "stop",
            "content": json.dumps({"items": values}),
        }

    models = SimpleNamespace(extract=model)
    service = SpecificationNames(models, None, None, SimpleNamespace(spec_vlm_batch=size))
    cache = {}
    await service.extract(data, cache, AsyncMock())
    assert set(cache) == {str(i) for i in range(size)}
    assert set(i for part in calls[1:] for i in part) == {0, size - 1}
    assert not validate_features({"items": [feature(0), feature(0)]}, data)


def offer(**changes):
    return dict(
        dict(
            supplier_id="s",
            supplier_name="Поставщик",
            offer_id="o",
            offer_version_id="v",
            currency="RUB",
            vat_mode="included",
            price_unit="шт.",
            price_quantity=D(1),
            retail_price=D(1000),
            discount_included=False,
            created_at=date(2026, 12, 9),
        ),
        **changes,
    )


def price_rule(**changes):
    return dict(
        dict(
            id="r",
            enabled=True,
            agreement_enabled=True,
            whole_supplier=True,
            discount_type="percentage",
            discount_value=D(10),
            priority=1,
            stacking_mode="exclusive",
            scopes=[],
        ),
        **changes,
    )


def priced(offers, rules=(), **context):
    return choose_price(
        query("Клапан"),
        offers,
        {"s": rules},
        {
            "date": date(2026, 12, 9),
            "comparison_currency": "RUB",
            "tax_comparison_mode": "estimate",
            **context,
        },
    )


def test_prices_and_agreements():
    result = priced([offer(), offer(supplier_id="b", retail_price=D(950))], [price_rule()])
    assert (
        result["purchase_price"],
        result["total"],
        D(result["discount_percent"]),
        result["contract_price"],
    ) == ("900.00", "1800.00", 10, None)
    assert priced([offer(wholesale_price=D(700))], [price_rule()])["purchase_price"] == "900.00"
    assert priced([offer()], [price_rule(valid_until=date(2026, 12, 8))])["discount_percent"] == "0"
    assert priced([offer()], [price_rule(project_code="X")])["discount_percent"] == "0"
    assert (
        priced([offer()], [price_rule(discount_type="fixed_price", discount_value=D(850))])[
            "contract_price"
        ]
        == "850.00"
    )
    assert priced([offer(retail_price=None, listed_price=D(450), vat_mode="unknown")])[
        "is_estimated"
    ]
    assert priced([offer(retail_price=None, listed_price=D(450))])["retail_price"] is None
    assert priced([offer(wholesale_price=D(700))])["contract_price"] is None
    assert not priced([offer(price_status="invalid")])
    assert not priced([offer(currency=None)])
    assert not priced([offer(vat_mode="unknown")], tax_comparison_mode="with_vat")
    assert not priced([offer(price_unit="компл.")])
    assert priced([offer(pack_quantity=D(10))])["actual_quantity"] == "10"
    assert priced([offer(), offer(vat_mode="unknown")])["vat_basis"] == "with_vat"


def test_round_trip_preserves_origin(tmp_path):
    doc = {
        "file_name": "проект.pdf",
        "items": [
            {
                "source": {
                    "Caption": "Клапан",
                    "Units": "шт.",
                    "Quantity": "2",
                    "Article": "00042",
                },
                "onec": {"name": "=1+1"},
                "matching": {"status": "matched"},
                "index": 3,
            }
        ]
        * 2,
    }
    book = template(doc)
    sheet = book.active
    sheet["A2"] = "не менять"
    sheet["M2"] = "Бренд"
    other = book.create_sheet("Проект")
    other["A1"] = "=1+2"
    src = tmp_path / "spec.xlsx"
    book.save(src)
    original = src.read_bytes()
    read, indexes = inspect_file(src, src.name, 50, 1_000_000)
    assert len(indexes) == 2 and read["items"][0]["Article"] == "00042"
    for r in read["items"]:
        r["pricing"] = priced([offer()], [price_rule()])
    out = tmp_path / "out.xlsx"
    export(src, read, indexes, out)
    w = load_workbook(out)
    s = w.active
    assert (
        w["Проект"]["A1"].value == "=1+2"
        and s["A2"].value == "не менять"
        and s["N2"].value == "00042"
    )
    assert s["M2"].value == "Бренд" and s["T2"].data_type == "s"
    assert (s["H2"].value, s["I2"].value, s["K2"].value, s["L2"].value) == (0.1, 900, 1000, 1800)
    assert s["AB2"].value == "Цена по прайсу — Поставщик" and s["J2"].value.date() == date(
        2026, 12, 9
    )
    assert src.read_bytes() == original
    sheet["Z1"] = "Другая графа"
    book.save(src)
    with pytest.raises(ValueError, match="Z"):
        inspect_file(src, src.name, 50, 1_000_000)


def test_upgrade_old_price_columns_and_replace_output_on_repeat(tmp_path):
    ids = [("0003", "004A"), ("0004", None), (None, "0005"), (None, None), ("007", "007")]
    doc = {"items": [{"Caption": "Исходное имя", "Article": "Из спецификации"} for _ in ids]}
    legacy = tmp_path / "legacy.xlsx"
    book = template(doc)
    sheet = book.active
    for address, value in {
        "Z1": "Источник цены",
        "AA1": "Ед. изм. поставщика",
        "AB1": "Кол-во поставщика",
        "Z2": "Старая цена",
        "AA2": "Старая единица",
        "AB2": 77,
        "I2": 123,
        "AB9": 99,
        "I9": 999,
    }.items():
        sheet[address] = value
    sheet["Z2"].hyperlink = "https://old.example/"
    sheet["AA2"].fill = PatternFill("solid", fgColor="FF123456")
    sheet["AA2"].comment = Comment("Примечание к единице", "Оператор")
    book.save(legacy)
    book.close()
    items, indices = inspect_file(legacy, legacy.name, 50, 1_000_000)
    assert set(items["items"][0]["original_columns"]).isdisjoint({"I", "Z", "AA", "AB"})
    for i, (item, (code, mpn)) in enumerate(zip(items["items"], ids, strict=True)):
        item["pricing"] = priced([offer()]) | dict(
            product_name=f"Карточка {i}",
            product_article=code,
            product_mpn=mpn,
            product_card_url=f"https://catalog.example/?product={UUID(int=i + 1)}",
            source_url="https://supplier.example/price" if i == 0 else None,
        )
    out = tmp_path / "new.xlsx"
    export(legacy, items, indices, out)
    book = load_workbook(out)
    sheet = book.active
    assert sheet.max_column == 31 and sheet["Z2"].value == "Карточка 0"
    assert [sheet[f"AA{i}"].value for i in indices] == [
        "0003 / 004A",
        "0004",
        "0005",
        None,
        "007 / 007",
    ]
    assert all(sheet[f"AA{i}"].number_format == "@" for i in indices)
    assert sheet["AB2"].hyperlink.target == "https://supplier.example/price"
    assert sheet["AB3"].value == "Цена по прайсу — Поставщик" and sheet["AB3"].hyperlink is None
    assert (
        sheet["AC2"].value
        == sheet["AC2"].hyperlink.target
        == items["items"][0]["pricing"]["product_card_url"]
    )
    assert (
        sheet["AD2"].fill.fgColor.rgb == "FF123456"
        and sheet["AD2"].comment.text == "Примечание к единице"
    )
    assert sheet["AA2"].comment is None and sheet["AE9"].value is None and sheet["I9"].value is None
    book.close()
    reread, same = inspect_file(out, out.name, 50, 1_000_000)
    assert (
        same == indices
        and reread["items"][0]["original_columns"] == items["items"][0]["original_columns"]
    )
    items["items"][0]["pricing"] = {"status": "not_found", "reason": "Совпадений нет"}
    final = tmp_path / "repeated.xlsx"
    export(out, items, indices, final)
    book = load_workbook(final)
    assert book.active.max_column == 31
    assert all(cell.value is None and cell.hyperlink is None for cell in book.active["Z2:AE2"][0])
    assert book.active["AB2"].comment is None and book.active["I2"].comment.text == "Совпадений нет"
    book.close()


def test_catalog_origin_uses_configured_publication(settings):
    settings.http_bind_ip = "2001:db8::3"
    settings.http_host_port = "8123"
    assert settings.catalog_origin == "http://[2001:db8::3]:8123"
    settings.http_bind_ip = "0.0.0.0"
    with pytest.raises(ValueError, match="APP_PUBLIC_ORIGIN"):
        _ = settings.catalog_origin
    settings.app_public_origin = "https://catalog.example"
    assert settings.catalog_origin == "https://catalog.example"


async def test_grounded_fields_survive_unsupported_model_property_without_retry():
    source = query("Фланец специальной серии Ду40")
    reply = {
        "row_id": 0,
        "characteristics": [
            {"name": "Условный проход", "value": "40", "unit": None, "evidence": "Ду40"},
            {"name": "Марка стали", "value": "Ст.35", "unit": None, "evidence": "Ст.35"},
        ],
    }
    model = AsyncMock(return_value={"finish": "stop", "content": json.dumps({"items": [reply]})})
    service = SpecificationNames(
        SimpleNamespace(extract=model), None, None, SimpleNamespace(spec_vlm_batch=10)
    )
    cache = {}
    await service.extract([source], cache, AsyncMock())
    assert model.await_count == 1
    assert any(f["value"] == "40" for f in cache["0"]["verified"])
    assert cache["0"]["attempts"][0]["errors"][0]["category"] == "ungrounded"


async def test_indexed_candidate_outside_vector_results():
    from app.domain.specification_evidence import validate_row

    data = query("Провод МКШ 5х0,75")
    index = SimpleNamespace(search=AsyncMock(return_value=[[("wrong", 0.99)]]))

    def card(n):
        return {
            "name": n,
            "provenance": {},
            "common": [],
            "offer_facts": [{"id": "offer", "name": n}],
        }

    catalog = SimpleNamespace(
        additional_candidates=AsyncMock(return_value={"0": ["correct", "wrong"]}),
        cards=AsyncMock(
            return_value={"wrong": card("Кабель МКШ 4х0,75"), "correct": card("Кабель МКШ 5х0,75")}
        ),
    )
    service = SpecificationNames(
        SimpleNamespace(embed=AsyncMock(return_value=[[0.5]])),
        index,
        catalog,
        SimpleNamespace(spec_top_k=50, spec_embedding_batch=10),
    )
    features = {"0": {"verified": validate_row(data, [])[0]}}
    assert (await service.match([data], features, "collection"))["0"] == [
        "correct",
        "name",
        None,
        ["offer"],
    ]
    assert [c["source"] for c in features["0"]["candidates"]] == ["qdrant", "postgres"]
