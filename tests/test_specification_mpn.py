# tests/test_specification_mpn.py
"""Совпадение артикула, проверка исполнения и коммерческий результат независимы."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application.specification_pricing import SpecificationPricing
from app.domain.specification_article_codes import article, possible_codes, spellings
from app.domain.specification_article_matching import decide
from app.domain.specification_inputs import prepare
from app.domain.specification_review import make_registry
from app.infrastructure.database.specification import SpecificationCatalog
from app.infrastructure.specification_io import rows


def query(name, code="", brand=""):
    return dict(name=name, article=code, brand=brand, row_id=0, note="", quantity="1", unit="шт")


def card(code="AB-0007", brand="Acme", title="Кран", **kw):
    return dict(name=title, brand=brand, mpn=code, **kw)


def match(r, cards):
    hits = {}
    for pid, c in cards.items():
        hits.setdefault(article(c["mpn"]), []).append(pid)
    f = prepare(r, [])
    result = decide(r, hits, cards, f)
    return (result[0] if result else None), f["article_decision"]


@pytest.mark.parametrize("title", ["Кран AB-0007", "Кран ab‑0007", "Кран AB—0007", "Кран AB−0007."])
def test_known_product_unknown_manufacturer_requires_type(title):
    result, decision = match(query(title), {"p": card()})
    assert result == "p" and decision["kind"] == "unique_mpn_type"
    assert decision["codes"][0]["source"] == "Caption"
    assert not match(query("Изделие AB-0007"), {"p": card()})[0]
    assert match(query("Изделие ACME AB-0007"), {"p": card()})[0] == "p"
    assert match(query("Кран Orion AB-0007"), {"p": card()})[1]["kind"] == "conflict"


def test_whole_codes_and_context():
    for value in (
        "AB-7",
        "AB-007",
        "AB-0007X",
        "AB-0007-01",
        "AB-0007.2",
        "AB-0007/2",
        "XX-AB-0007",
        "для AB-0007",
    ):
        assert not match(query("Кран " + value), {"p": card()})[0]
    assert not match(query("Кран AB-0007X", "AB-0007", "Acme"), {"p": card()})[0]
    assert "ab−12" in spellings("ab-12")
    for value in (
        "ГОСТ 7798-70",
        "ГОСТ Р 12345",
        "M20x80",
        "М20х80",
        "DN25",
        "IP54",
        "100х50мм",
        "6-12мм",
        "Ø20мм",
        "100x100x50",
        "DIN9021",
        "RAL 7035",
    ):
        assert not possible_codes(value) & {value.lower(), value.split()[-1].lower()}


def test_brand_and_configuration_are_positive_evidence():
    products = {"a": card(), "b": card(brand="Второй")}
    assert match(query("Кран", "AB-0007"), products)[1]["kind"] == "ambiguous"
    assert match(query("Кран Второй AB-0007"), products)[0] == "b"
    assert match(query("Кран Второй AB-0007", brand="Acme"), products)[1]["kind"] == "conflict"
    assert match(query("Насос AB-0007", brand="Acme"), products)[1]["kind"] == "conflict"
    variants = {"p": card(title="Кран Ду15"), "q": card(title="Кран DN25")}
    assert match(query("Кран AB-0007", "", "Acme"), variants)[0] is None
    assert match(query("Кран AB-0007 Ду25"), variants)[0] == "q"
    variants["q"] = card()
    assert not match(query("Кран AB-0007 Ду25"), variants)[0]
    assert match(query("Кран AB-0007 Ду25", brand="Acme"), {"q": card()})[0] == "q"
    assert (
        match(
            query("Кран AB-0007 Ду25", brand="Acme"),
            {"p": card(common=[dict(name="Условный диаметр DN", value="15")])},
        )[1]["kind"]
        == "conflict"
    )


def test_seller_code_on_its_own_does_not_prove_mpn():
    row = query("Кран", "000987", "Acme")
    data = prepare(row, [])
    seller = card(
        code=None, offer_facts=[dict(id="o", supplier_id="s", article="000987", name="Кран")]
    )
    assert not decide(row, {"000987": ["p"]}, {"p": seller}, data)
    assert data["article_decision"]["kind"] == "supplier_only"
    assert data["article_decision"]["matches"][0]["suppliers"] == [
        dict(supplier_id="s", offer_id="o")
    ]


def test_two_sources_and_one_product_with_several_sellers():
    a = card(offer_facts=[dict(id=i, name="Кран AB-0007", supplier_id=i) for i in ("1", "2")])
    products = {"a": a, "b": card("CD-021")}
    r = query("Кран Acme AB-0007 Ду15", "CD-021")
    result, decision = match(r, products)
    assert result == "b" and decision["kind"] == "brand_mpn"
    assert [(c["source"], c["code"]) for c in decision["codes"]] == [("Article", "cd-021")]
    r["article"] = "UNLISTED"
    assert not decide(r, {"ab-0007": ["a"]}, products, prepare(r, []))
    r["article"] = ""
    f = prepare(r, [])
    picked = decide(r, {"ab-0007": ["a"]}, products, f)
    assert picked[:2] == ["a", "article_in_name"] and picked[3] == ["1", "2"]
    for v in picked[5].values():
        assert v["match_status"] == "exact" and not v["order_allowed"]
        assert any(p["name"] == "Условный проход" for p in v["unconfirmed_characteristics"])
    assert any(p["source"] == "Caption" and p["value"] == "AB-0007" for p in f["characteristics"])


def test_several_sellers_must_not_hide_different_versions():
    a = card(offer_facts=[dict(id=i, name="Кран Ду" + i, supplier_id=i) for i in ("15", "25")])
    assert match(query("Кран Acme AB-0007"), {"p": a})[1]["kind"] == "ambiguous"
    r = query("Кран Acme AB-0007 Ду15")
    assert decide(r, {"ab-0007": ["p"]}, {"p": a}, prepare(r, []))[3] == ["15"]


@pytest.mark.asyncio
async def test_mapper_keeps_match_without_tariff_and_searches_names_even_on_conflict():
    doc = {
        "items": [
            {
                "source": dict(
                    Caption="Кран ACME AB-0007 Ду" + dn,
                    Article="AB-0007",
                    Quantity="1",
                    Units="шт",
                )
            }
            for dn in ("15", "25")
        ]
    }
    documents = AsyncMock()
    documents.load.return_value = doc, [2, 3], rows(doc, 10)
    documents.checkpoint.return_value = {}
    catalog = AsyncMock()
    catalog.articles.return_value = {"ab-0007": ["p"]}
    catalog.cards.return_value = {"p": card(title="Кран DN15")}
    catalog.commercial.return_value = ({}, {})
    catalog.export_products.return_value = {
        ("p", None): dict(product_name="Кран DN15", product_mpn="AB-0007")
    }
    names = AsyncMock()

    async def extract(items, cache, save):
        for r in items:
            cache[str(r["row_id"])] = dict(**prepare(r, []), attempts=[], status="extracted")

    names.extract.side_effect = extract
    vectors = AsyncMock()
    vectors.current.return_value = (None, False)
    names.match.return_value = {}
    service = SpecificationPricing(
        documents,
        catalog,
        names,
        vectors,
        AsyncMock(),
        SimpleNamespace(spec_embedding_batch=10, catalog_origin="https://example.org"),
    )
    options = dict(articles=True, names=True, budget=True, refresh=False, comparison_currency="RUB")
    await service.execute(dict(parameters=options, lease_token="unit-test"))
    names.match.assert_awaited_once()
    assert len(names.match.await_args.args[0]) == 2
    assert catalog.articles.await_args.args[0] == {"ab-0007"}
    first, second = make_registry(doc, [2, 3])
    p = first["automatic"]
    assert p["product_id"] == "p" and p["match_method"] == "article"
    assert p["match_status"] == "exact" and p["status"] == "no_price"
    assert not p["order_allowed"] and p["product_mpn"] == "AB-0007"
    assert not second["automatic"]["total"] and second["automatic"]["match_status"] == "conflict"


@pytest.mark.asyncio
async def test_article_queries_batch_db_fields_and_titles():
    context = AsyncMock()
    engine = SimpleNamespace(connect=lambda: context)
    conn = context.__aenter__.return_value
    conn.execute.side_effect = [[("ab–123", "a")], [], [], [("ab-123", "b")]]
    catalog = SpecificationCatalog(engine, None)
    assert await catalog.articles({"ab-123"}) == {"ab-123": {"a", "b"}}
    statements = [str(call.args[0]) for call in conn.execute.await_args_list]
    assert "spec_article" in statements[0] and "~*" in statements[-1]


def test_disputed_catalog_attribute_is_not_an_unrequested_requirement():
    pn = dict(name="Номинальное давление", value="16", unit=None)
    offered = card(
        common=[pn],
        offer_facts=[dict(id=i, name="Кран Ду15", supplier_id=i) for i in ("1", "2")],
        provenance=dict(
            current_conflicts=[pn["name"]],
            sources=[
                dict(signature=["1"]),
                dict(signature=["2"], excluded=[pn["name"]], additional=[dict(pn, value="25")]),
            ],
        ),
    )

    def choose(name):
        row = query(name, "AB-0007", "Acme")
        return decide(row, {"ab-0007": ["p"]}, {"p": offered}, prepare(row, []))

    selected = choose("Кран Ду15")
    assert selected[3] == ["1", "2"]
    for entry in selected[5].values():
        assert entry["match_status"] == "exact" and not entry["order_allowed"]
        assert "16, 25" in entry["technical_comment"]
    assert choose("Кран Ду15 PN25")[3] == ["2"]
    assert not choose("Кран Ду25")


def test_series_in_titles_with_different_full_articles_is_not_mpn():
    row = query("Эмаль серия AZ-099")
    props = prepare(row, [])
    cards = {}
    for suffix in ("001", "002"):
        name = f"Эмаль Acme AZ-099, 25 кг 00-{suffix}"
        cards[suffix] = card(
            None,
            title=name,
            model="AZ-099",
            offer_facts=[dict(name=name, id=suffix, article="00-" + suffix, supplier_id="seller")],
        )
    assert not decide(row, {"az-099": list(cards)}, cards, props)
    assert props["article_decision"]["kind"] == "supplier_only"


@pytest.mark.parametrize("suffix", ["-X", ".02", "/A", "B", "‑01"])
def test_missing_extension_in_either_column_never_becomes_exact(suffix):
    full = "AB-0007" + suffix
    for direct, caption in (("AB-0007", full), (full, "AB-0007")):
        pid, d = match(query("Кран Acme " + caption, direct), {"p": card()})
        assert not pid and d["kind"] == ("miss" if direct == full else "conflict")
        assert f"Артикул (N) — {direct}" in d["summary"]
        assert all(c["source"] == "Article" for c in d["codes"])
        if direct != full:
            assert f"Наименование (C) — {caption}" in d["summary"]
    assert match(query("Кран Acme " + full, "неизвестный"), {"p": card(full)})[0] is None
    assert match(query("Кран Acme " + full), {"p": card(full)})[0] == "p"


def test_offer_execution_is_checked_even_inside_one_card():
    a = card(
        offer_facts=[
            dict(id="1", mpn="AB-0007", name="Кран"),
            dict(id="2", mpn="CD-0031", name="Кран"),
        ]
    )
    hits = {"ab-0007": ["p"], "cd-0031": ["p"]}
    row = query("Кран ACME AB-0007", "CD-0031")
    detail = prepare(row, [])
    assert not decide(row, hits, {"p": a}, detail)
    assert detail["article_decision"]["kind"] == "conflict"
    assert all(not o["accepted"] for o in detail["candidates"][0]["offers"])
    row = query("Кран ACME AB-0007")
    assert decide(row, hits, {"p": a}, prepare(row, []))[3] == ["1"]
    a["offer_facts"][1] = dict(id="2", name="Кран Acme AB-0007-X")
    assert decide(row, hits, {"p": a}, prepare(row, []))[3] == ["1"]


def test_distinct_brands_in_one_card_and_accessory_title():
    a = card(
        offer_facts=[
            dict(id="1", brand="Acme", name="Кран"),
            dict(id="2", brand="Orion", name="Кран для Acme"),
        ]
    )
    assert match(query("Кран AB-0007"), {"p": a})[1]["kind"] == "ambiguous"
    row = query("Кран Acme AB-0007")
    assert decide(row, {"ab-0007": ["p"]}, {"p": a}, prepare(row, []))[3] == ["1"]
    assert (
        match(query("Кран Acme AB-0007"), {"p": card(brand="Orion", title="Кран для Acme")})[1][
            "kind"
        ]
        == "conflict"
    )


def test_ambiguous_mpn_menu_prioritizes_different_versions():
    from app.domain.specification_variants import shortlist

    row = query("Кран Acme AB-0007")
    c = card(
        offer_facts=[
            dict(id=str(i), supplier_id=str(i), name="Кран Ду" + dn)
            for i, dn in enumerate(["15", "15", "15", "25", "40"])
        ]
    )
    props = prepare(row, [])
    assert not decide(row, {"ab-0007": ["p"]}, {"p": c}, props)
    assert {o["execution"]["Условный проход"] for _, o in shortlist(props)[:3]} == {
        "15",
        "25",
        "40",
    }


def test_dimensions_standards_and_supplier_sku_are_not_codes():
    from app.domain.specification_article_codes import requested_codes

    for value in ("100 x 50 мм", "M20 x 80", "25 мм", "10000 х 20000 мм", "ГОСТ Р ИСО 12345-2021"):
        codes = requested_codes(query(value, value))
        assert not codes["Article"] and not codes["Caption"]
        assert "ab-0007" in possible_codes(f"Кран {value}, AB-0007")
    row = query("Кран Acme", "000987")
    seller = card(
        None,
        title="Кран Acme 000987",
        offer_facts=[
            dict(id="o", supplier_id="s", article="000987", sku="000987", name="Кран Acme 000987")
        ],
    )
    data = prepare(row, [])
    assert not decide(row, {"000987": ["p"]}, {"p": seller}, data)
    assert "Артикул (N) — 000987" in data["article_decision"]["summary"]


def test_same_manufacturer_and_mpn_different_supplier_descriptions():
    row = query("Кран Acme AB-0007")
    cards = {
        pid: card(title=name, offer_facts=[dict(id=pid, name=name, supplier_id=pid)])
        for pid, name in [("a", "Кран ACME AB-0007"), ("b", "Кран шаровой AB-0007 Acme")]
    }
    selected = decide(row, {"ab-0007": list(cards)}, cards, prepare(row, []))
    assert set(selected[5]) == {"a", "b"}
    cards["b"]["execution"] = "другое"
    cards["a"]["execution"] = "основное"
    assert match(row, cards)[1]["kind"] == "ambiguous"


def test_unknown_does_not_confirm_a_distinguishing_attribute():
    row = query("Кран Acme AB-0007")
    assert not match(row, {"a": card(brand="Orion"), "b": card(brand=None)})[0]
    assert not match(dict(row, brand="Orion"), {"b": card(brand=None)})[0]
    assert not match(
        row, {"p": card(title="Кран Acme AB-0007-X", offer_facts=[dict(id="o", name="Кран")])}
    )[0]
    assert not match(row, {"a": card(title="Кран шаровой"), "b": card(title="Кран игольчатый")})[0]
    cards = {
        dn: card(
            common=[dict(name="Условный проход", value=dn, unit=None)],
            offer_facts=[dict(id=dn, name="Кран")],
        )
        for dn in ("15", "25")
    }
    assert match(row, cards)[1]["kind"] == "ambiguous"
    assert match(query("Кран Acme AB-0007 Ду25"), cards)[0] == "25"


def test_bare_numeric_seller_code_repeated_in_title_needs_independent_proof():
    row = query("Кран Acme", "000987")
    seller = card(
        None,
        title="Кран Acme 000987",
        offer_facts=[dict(id="o", supplier_id="s", article="000987", name="Кран Acme 000987")],
    )
    hits = {"000987": ["p"]}
    assert not decide(row, hits, {"p": seller}, prepare(row, []))
    assert decide(row, hits, {"p": dict(seller, mpn="000987")}, prepare(row, []))[0] == "p"


def test_purpose_before_manufacturer_is_not_a_reference_to_an_accessory():
    assert match(query("Кран для манометра Acme AB-0007"), {"p": card()})[0] == "p"
    for phrase in ("Кран для", "Крышка для крана", "Кран аналог", "Кран совместимый с"):
        assert not match(query(phrase + " Acme AB-0007"), {"p": card()})[0]


def test_zeros_mixed_dashes_and_other_unlisted_execution():
    assert "ab‐1–2-03" in spellings("ab-1-2-03")
    for caption, direct, code in (
        ("AB-0007-X.", "AB-0007", "AB-0007"),
        ("AB-0007", "AB-007", "AB-0007"),
        ("AB-0007-X", "AB-0007-Y", "AB-0007-X"),
    ):
        result, decision = match(query("Кран Acme " + caption, direct), {"p": card(code)})
        assert not result and decision["kind"] == ("conflict" if direct == code else "miss")
