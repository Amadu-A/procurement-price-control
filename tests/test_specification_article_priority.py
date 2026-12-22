# tests/test_specification_article_priority.py
"""Совместный подбор из исходного артикула и технического описания."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.application.specification_name_matching import SearchUnavailable, SpecificationNames
from app.application.specification_pricing import SpecificationPricing
from app.domain import specification_article_codes as codes
from app.domain.specification_grounding import grounded
from app.domain.specification_inputs import prepare
from app.domain.specification_review import make_registry
from app.infrastructure.specification_io import inspect_file, rows, template


def test_source_before_extraction(monkeypatch):
    spy = Mock(return_value={"bad-01"})
    monkeypatch.setattr(codes, "possible_codes", spy)
    found = codes.requested_codes(dict(article=" 00001‑A ", name="Кран BAD-01"))
    spy.assert_not_called()
    assert found == {"Article": {"00001-a"}, "Caption": set()}


def product(code, dn="15", brand="Atlas"):
    name = f"Кран {brand} Ду{dn}"
    return dict(
        name=name,
        mpn=code,
        brand=brand,
        articles=[code],
        common=[],
        provenance={},
        offer_facts=[dict(id=code, name=name, mpn=code, brand=brand, parameters=[])],
    )


def tariff(code, amount=100):
    return dict(
        product_id=code,
        supplier_id=code,
        supplier_name="Продавец " + code,
        offer_id=code,
        offer_version_id="v" + code,
        currency="RUB",
        vat_mode="included",
        price_unit="шт.",
        price_quantity=Decimal(1),
        retail_price=Decimal(amount),
        discount_included=False,
        created_at=date(2026, 12, 9),
        original_name="Кран Atlas Ду15",
        mpn_raw=code,
    )


async def calculation(source, cards, tariffs, *, state=None, hits=None, outage=None, **options):
    doc = {"items": [{"source": dict(Quantity="1", Units="шт", Brand="Atlas", **source)}]}
    documents = AsyncMock()
    documents.load.return_value = doc, [2], rows(doc, 10)
    documents.checkpoint.return_value = {} if state is None else state
    catalog = AsyncMock()
    catalog.articles.side_effect = lambda keys: (
        {k: [k.upper()] for k in keys if k.upper() in cards} if hits is None else hits
    )
    catalog.cards.side_effect = lambda ids, **kw: {k: cards[k] for k in ids}
    catalog.commercial.return_value = (tariffs, {})
    catalog.additional_candidates.side_effect = lambda plans: {k: list(cards) for k in plans}
    catalog.export_products.return_value = {}
    settings = SimpleNamespace(spec_embedding_batch=10, catalog_origin="https://example.org")
    vectors = AsyncMock()
    vectors.current.return_value = (None, False)
    if outage == "index":
        vectors.current.side_effect = SearchUnavailable()
    elif outage == "articles":
        catalog.articles.side_effect = SearchUnavailable()
    elif outage == "names":
        catalog.additional_candidates.side_effect = SearchUnavailable()
    names = SpecificationNames(None, vectors, catalog, settings)

    async def extract(items, cache, save):
        for r in items:
            cache.setdefault(
                str(r["row_id"]), dict(**prepare(r, []), attempts=[], status="extracted")
            )

    names.extract = extract
    runner = SpecificationPricing(documents, catalog, names, vectors, documents, settings)
    parameters = (
        dict(
            articles=True,
            names=True,
            budget=False,
            comparison_currency="RUB",
            tax_comparison_mode="estimate",
        )
        | options
    )
    await runner.execute(dict(parameters=parameters, lease_token="test"))
    return doc["items"][0], make_registry(doc, [2])[0], catalog


@pytest.mark.asyncio
async def test_exact_and_independent_alternative():
    main, alt = "AB-01", "ZZ-02"
    item, registry, catalog = await calculation(
        dict(Caption="Кран Atlas Ду15", Article=main),
        {k: product(k) for k in (main, alt)},
        {main: [tariff(main)], alt: [tariff(alt, 10)]},
    )
    catalog.additional_candidates.assert_awaited()
    assert item["pricing"]["offer_id"] == main
    choices = [c for c in registry["choices"] if c["selectable"]]
    assert [c["offer_id"] for c in choices] == [main, alt]
    assert choices[0]["found_by"] == ["Article", "name"]
    assert choices[1]["found_by"] == ["name"]
    assert not choices[1]["order_allowed"]


@pytest.mark.parametrize("value", [None, "", "   ", "—", "−", "н/д", "не указан"])
def test_empty_source_is_not_a_constraint(value):
    src = dict(Caption="Кран Atlas AB-01", Article=value)
    for data in [src, dict(source=src, Article="ZZ-7", onec={"Article": "ZZ-5"})]:
        r = rows({"items": [data]}, 1)[0]
        assert not r["article"] and "ab-01" in codes.requested_codes(r)["Caption"]


def test_numeric_mask_nested_precedence_and_zero(tmp_path):
    src = dict(Caption="Кран Atlas AB-01", Article=0)
    item = dict(source=src, Article="XYZ", pricing={"product_mpn": "ABC"})
    assert rows({"items": [item]}, 1)[0]["article"] == "0"
    assert codes.requested_codes(dict(article=0, name="AB-01")) == {
        "Article": {"0"},
        "Caption": set(),
    }
    book = template({"items": [item]})
    sheet = book.active
    sheet["N2"].value = 2404
    sheet["N2"].number_format = "00000000000"
    book.save(tmp_path / "input.xlsx")
    doc, _ = inspect_file(tmp_path / "input.xlsx", "input.xlsx", 5, 1000000)
    assert rows(doc, 1)[0]["article"] == "00000002404"
    assert rows({"items": [dict(src, Article=2404)]}, 1)[0]["article"] == "2404"


def test_vlm_does_not_duplicate_article_but_keeps_model():
    row = dict(name="Кран модель: ZZ-02, артикул: ZZ-02", article="AB-01", note="", brand="")
    facts, errors = grounded(
        row,
        [
            dict(name=name, value="ZZ-02", evidence="ZZ-02", unit=None)
            for name in ("Артикул", "Модель")
        ],
    )
    assert errors and len(facts) == 1
    props = prepare(row, facts)["characteristics"]
    assert [f["value"] for f in props if f["name"] == "Артикул"] == ["AB-01"]
    assert any(f["name"] == "Модель" and f["value"] == "ZZ-02" for f in props)


@pytest.mark.parametrize("code", ["AB-01.", "(AB-01)", "«AB-01»", "AB-01,", "AB-01X"])
async def test_miss_cannot_fall_back_to_caption(code):
    item, registry, catalog = await calculation(
        dict(Caption=f"Кран Atlas Ду15 {code}", Article=code),
        {"AB-01": product("AB-01")},
        {"AB-01": [tariff("AB-01")]},
    )
    assert catalog.articles.await_args_list[0].args[0] == {code.lower()}
    assert catalog.articles.await_count == (1 if code.endswith("X") else 2)
    assert not item["pricing"]["total"]
    (option,) = registry["choices"]
    assert option["requested_article"] == code and option["found_article"] == "AB-01"
    assert option["selectable"] and not option["order_allowed"]
    assert option["pricing_eligibility"] == "reference_only"
    assert all(
        not codes for codes, _ in catalog.additional_candidates.await_args_list[0].args[0].values()
    )


async def test_real_suffix_has_priority_and_forbidden_replacement_has_no_button():
    cards = {k: product(k) for k in ("AB-01", "AB-01.")}
    prices = {k: [tariff(k)] for k in cards}
    item, registry, catalog = await calculation(
        dict(Caption="Кран Atlas Ду15", Article="AB-01.", Note="Без аналогов"), cards, prices
    )
    catalog.articles.assert_awaited_once_with({"ab-01."})
    assert item["pricing"]["offer_id"] == "AB-01."
    assert [x["offer_id"] for x in registry["choices"]] == ["AB-01."]
    _, registry, _ = await calculation(
        dict(Caption="Кран Atlas Ду15", Article="BAD-02", Note="Замена запрещена"), cards, prices
    )
    assert not registry["choices"]


async def test_without_tariff_and_second_seller():
    cards = {k: product(k) for k in ("AB-01", "ZZ-02")}
    prices = {"ZZ-02": [tariff("ZZ-02", 1)]}
    src = dict(Caption="Кран Atlas Ду15", Article="AB-01")
    item, registry, _ = await calculation(src, cards, prices)
    assert item["pricing"]["status"] == "no_price"
    assert item["pricing"]["product_id"] == "AB-01" and not item["pricing"]["total"]
    assert registry["choices"][0]["pricing_eligibility"] == "reference_only"
    cards["AB-01"]["offer_facts"].append(dict(id="seller2", mpn="AB-01", name="Кран Atlas Ду15"))
    prices["AB-01"] = [dict(tariff("AB-01"), offer_id="seller2", supplier_id="seller2")]
    item, _, _ = await calculation(src, cards, prices)
    assert item["pricing"]["offer_id"] == "seller2"


async def test_resume_and_reject_wrong_dn_before_ranking():
    cards = {"AB-01": product("AB-01", "25"), "ZZ-02": product("ZZ-02")}
    state = {"extraction_version": [15], "exact": {"0": ["wrong"]}, "features": {"0": {}}}
    args = (
        dict(Caption="Кран Atlas Ду15", Article="AB-01"),
        cards,
        {k: [tariff(k)] for k in cards},
    )
    a, first, _ = await calculation(*args, state=state, outage="index")
    assert a["characteristic_extraction"]["name_search"]
    assert not a["pricing"]["total"] and a["pricing"]["match_status"] == "conflict"
    assert first["choices"][0]["offer_id"] == "ZZ-02"
    _, second, catalog = await calculation(*args, state=state)
    catalog.articles.assert_not_awaited()
    catalog.additional_candidates.assert_not_awaited()
    assert first["choices"] == second["choices"]


@pytest.mark.parametrize("branch", ["articles", "names"])
async def test_local_branch_failure(branch):
    item, registry, _ = await calculation(
        dict(Caption="Кран Atlas Ду15", Article="AB-01"),
        {"AB-01": product("AB-01")},
        {"AB-01": [tariff("AB-01")]},
        outage=branch,
    )
    assert registry["choices"][0]["found_by"] == (["name"] if branch == "articles" else ["Article"])
    assert bool(item["pricing"]["total"]) == (branch == "names")


async def test_bad_caption_hint_does_not_veto_independent_match():
    item, registry, _ = await calculation(
        dict(Caption="Кран Atlas Ду15 BAD-01"),
        {"AB-01": product("AB-01")},
        {"AB-01": [tariff("AB-01")]},
    )
    facts = item["characteristic_extraction"]
    assert "bad-01" in facts["query"]["articles"]
    assert facts["article_decision"]["kind"] == "miss"
    assert item["pricing"]["match_method"] == "name"
    assert registry["choices"][0]["found_by"] == ["name"]


async def test_temperature_and_two_sellers_do_not_conceal_another_execution():
    cards = {k: product(k) for k in ("0001", "0002")}
    for pid, end in (("0001", "-40+60С"), ("0002", "120С")):
        title = f"Термометр Атлас L=64мм {end}"
        cards[pid]["name"] = cards[pid]["offer_facts"][0]["name"] = title
    item, registry, _ = await calculation(
        dict(Caption="Термометр Атлас L=64мм -40+60С", Article="0001"),
        cards,
        {k: [tariff(k)] for k in cards},
    )
    assert item["pricing"]["product_id"] == "0001"
    assert [v["offer_id"] for v in registry["choices"]] == ["0001"]


async def test_no_price_exact_stays_visible_when_budget_selects_another_offer():
    codes = ["AB-01", "ZZ-02", "ZZ-03", "ZZ-04"]
    cards = {k: product(k) for k in codes}
    offers = {k: [tariff(k)] for k in cards}
    offers["AB-01"][0].update(price_status="on_request", retail_price=None)
    item, registry, _ = await calculation(
        dict(Caption="Кран Atlas Ду15", Article="AB-01"), cards, offers, budget=True
    )
    price = item["pricing"]
    assert price["status"] == "reference" and not price["order_allowed"]
    assert price["product_id"] != "AB-01"
    assert price["unpriced_match"]["product_id"] == "AB-01"
    assert len(registry["choices"]) == 3
    assert registry["choices"][1]["offer_id"] == "AB-01"


async def test_reimport_keeps_n_not_aa(tmp_path):
    from app.infrastructure.specification_io import export

    source = dict(Caption="Кран Atlas Ду15", Article="AB-01X")
    item, _, _ = await calculation(
        source, {"AB-01": product("AB-01")}, {"AB-01": [tariff("AB-01")]}, budget=True
    )
    data = dict(items=[item], pricing_summary=dict(currency="RUB"))
    data["items"][0]["pricing"].update(product_mpn="AB-01")
    path = tmp_path / "source.xlsx"
    template(data).save(path)
    out = tmp_path / "export.xlsx"
    export(path, data, [2], out)
    parsed, _ = inspect_file(out, out.name, 5, 1000000)
    assert rows(parsed, 5)[0]["article"] == "AB-01X"


async def test_exact_does_not_promote_unknown_execution():
    cards = {k: product(k) for k in ("AB-01", "ZZ-02")}
    cards["ZZ-02"]["offer_facts"][0]["name"] = "Кран Atlas"
    item, registry, _ = await calculation(
        dict(Caption="Кран Atlas Ду15", Article="AB-01"),
        cards,
        {k: [tariff(k)] for k in cards},
    )
    assert item["pricing"]["offer_id"] == "AB-01"
    assert all(
        v["offer_id"] != "ZZ-02" or v["pricing_eligibility"] == "reference_only"
        for v in registry["choices"]
    )
