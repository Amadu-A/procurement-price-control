# tests/test_product_identity.py
"""Матрица идентификации, безопасные границы кодов и сравнение фактических цен."""

import json
import os
from decimal import Decimal
from itertools import permutations
from pathlib import Path

import pytest

from app.composition.container import Container
from app.domain.product_identity import Evidence, group_products
from app.infrastructure.database.catalog import Catalog, quote

CODE = "VX.051-N.05"
NAME = "Клапан водоразборный"


def groups(*rows):
    """Каждая запись представляет независимую строку одного из прайсов."""
    return group_products(
        {i: Evidence.from_values(row, row.get("source", i)) for i, row in enumerate(rows)}
    )


@pytest.mark.parametrize(
    ("model", "volts", "expected"), [("280A", 220, 2), ("280В", 380, 2), ("280В", 220, 1)]
)
def test_shimge_article_in_another_catalog_requires_same_execution(model, volts, expected):
    source = dict(
        brand="SHIMGE",
        model="XP50-12F-280В",
        mpn="XP50-12F-280В",
        article="ТСК/12345",
        variant="220 В",
        name="XP50-12F-280В. Насос, 220В",
    )
    other = dict(
        brand="SHIMGE",
        article="A9331",
        name=f"Насос XP50-12F-{model} PN10 1х{volts}В/50 Гц SHIMGE ТСК/12345",
    )
    for pair in permutations((source, other)):
        assert len(groups(*pair).members) == expected


def test_confirmed_order_pair_preserves_existing_article_group():
    label = {"name": NAME, "brand": "Завод"}
    old, api, other, extra = ("old", "01"), ("api", "01"), ("other", "40"), ("extra", "01")
    records = {
        old: Evidence.from_values({**label, "article": CODE}, old[0]),
        other: Evidence.from_values({**label, "article": CODE}, other[0]),
        api: Evidence.from_values(label, api[0]),
        extra: Evidence.from_values(label, extra[0]),
    }
    assert set(group_products(records).members) == {tuple(sorted((old, other))), (api,), (extra,)}
    assert set(group_products(records, order_pairs=[(old, api)]).members) == {
        tuple(sorted((old, api, other))),
        (extra,),
    }
    for change in ({"name": "Другое"}, {"brand": ""}, {"article": "ZZ-100"}, {"unit": "кг"}):
        changed = {**records, api: Evidence.from_values({**label, **change}, api[0])}
        changed[other] = Evidence.from_values({**label, "article": CODE, "unit": "шт"}, other[0])
        assert (api,) in group_products(changed, order_pairs=[(old, api)]).members


def test_distinct_order_codes_do_not_extend_a_group_transitively():
    label = {"name": NAME, "brand": "Завод"}
    pairs = [(("x", n), ("a", n)) for n in ("01", "02")]
    records = {
        key: Evidence.from_values({**label, "article": CODE} if key[0] == "x" else label, key[0])
        for pair in pairs
        for key in pair
    }
    result = group_products(records, order_pairs=pairs)
    assert set(result.members) == {(pairs[0][0], pairs[1][0]), (pairs[0][1],), (pairs[1][1],)}
    assert result.reasons["order_ambiguous"] == 2


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ({"mpn": CODE, "brand": "VALTEC"}, {"mpn": CODE, "brand": "Valtec"}),
        ({"mpn": CODE, "manufacturer": "Завод"}, {"article": CODE, "manufacturer": "Завод"}),
        ({"article": CODE, "brand": "A"}, {"mpn": CODE, "brand": "A"}),
        ({"article": CODE, "brand": "A"}, {"article": CODE.lower(), "brand": "A"}),
        ({"mpn": CODE, "brand": "A"}, {"name": f"Клапан модели {CODE}", "brand": "A"}),
        (
            {"article": CODE, "manufacturer": "Z"},
            {"name": f"Клапан ({CODE}).", "manufacturer": "Z"},
        ),
        ({"article": CODE, "brand": "VALTEC"}, {"article": CODE, "name": "Вентиль Valtec"}),
        ({"mpn": CODE, "brand": "VALTEC"}, {"name": f"Клапан VALTEC {CODE}"}),
        ({"article": CODE, "brand": "VALTEC", "name": NAME}, {"article": CODE, "name": NAME}),
        ({"article": CODE, "name": NAME}, {"mpn": CODE, "name": NAME}),
        ({"article": CODE, "name": NAME}, {"name": f"{NAME} (арт. {CODE})"}),
        ({"mpn": CODE, "article": "001"}, {"mpn": CODE, "article": "002"}),
        ({"model": CODE, "brand": "A"}, {"article": CODE, "brand": "A"}),
        ({"article": "04013", "brand": "A"}, {"name": "Гель арт. 04013", "brand": "A"}),
        (
            {"article": "04013", "name": "Анаэробный герметик"},
            {"name": "Анаэробный герметик 04013"},
        ),
        (
            {"article": CODE, "unit": "шт.", "brand": "A", "price": 51},
            {"article": CODE, "unit": "шт", "brand": "A", "pack_quantity": 10, "price": 80},
        ),
    ],
)
def test_positive_matrix_is_symmetric(left, right):
    assert groups(left, right).members == groups(right, left).members == [(0, 1)]


@pytest.mark.parametrize(
    "field",
    [
        "brand",
        "manufacturer",
        "mpn",
        "unit",
        "model",
        "series",
        "mark",
        "technical_characteristics",
        "size",
        "variant",
        "execution",
        "configuration",
        "kit",
    ],
)
def test_known_conflict_precedes_positive_evidence(field):
    a = {"article": CODE, "name": NAME, "brand": "Valtec", field: "одно"}
    b = {**a, field: "другое"}
    result = groups(a, b)
    assert result.members == [(0,), (1,)] and result.reasons[field]


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ({"article": "04013"}, {"article": "4013"}),
        (
            {"name": NAME, "sku": "100", "ens_number": "200", "jde_number": "300"},
            {"name": NAME, "sku": "100", "ens_number": "200", "jde_number": "300"},
        ),
        ({"article": CODE, "name": "Кран"}, {"article": CODE, "name": "Кран"}),
        ({"article": "AB-12", "brand": "Z"}, {"name": "Муфта для AB-12", "brand": "Z"}),
        (
            {"name": "Муфта для HL310N HL HL840", "article": "HL840", "brand": "HL"},
            {"article": "HL310N", "brand": "HL"},
        ),
        ({"article": "15", "brand": "A"}, {"name": "Вентиль 15 мм", "brand": "A"}),
        (
            {"article": "2102", "name": "Коллектор", "brand": "Элит-Металл"},
            {"article": "2102", "name": "Плита пенополистирольная", "brand": "Автопласт"},
        ),
        ({"model": CODE, "brand": "A"}, {"model": CODE, "brand": "A"}),
        ({"series": "AB-2", "brand": "A"}, {"mpn": "AB-2", "brand": "A"}),
        ({"model": CODE, "name": NAME}, {"article": CODE, "name": NAME}),
        (
            {"source": 1, "article": CODE, "brand": "A", "name": "Крюк двухсторонний"},
            {"source": 1, "article": CODE, "brand": "A", "name": "Крюк односторонний"},
        ),
    ],
)
def test_missing_or_ambiguous_evidence(left, right):
    assert groups(left, right).members == groups(right, left).members == [(0,), (1,)]


@pytest.mark.parametrize(
    "longer",
    [
        CODE + "0",
        CODE + "-G",
        CODE + ".01",
        CODE + "/1",
        CODE + "+",
        CODE + "_1",
        "0" + CODE,
        "F-" + CODE,
    ],
)
def test_reject_partial_code(longer):
    assert groups(
        {"mpn": CODE, "brand": "A"}, {"name": f"Модель {longer}", "brand": "A"}
    ).members == [(0,), (1,)]


def test_ambiguous_bridge_is_independent_of_order():
    rows = [
        {"article": CODE, "brand": "A", "size": "DN15"},
        {"article": CODE, "brand": "A"},
        {"article": CODE, "brand": "A", "size": "DN20"},
    ]
    for order in permutations(rows):
        result = groups(*order)
        assert result.members == [(0,), (1,), (2,)] and result.reasons["ambiguous"] == 1
    assert groups(rows[0], rows[1]).members == [(0, 1)]


def test_name_only_occurrences_cannot_confirm_each_other():
    result = groups(
        {"article": CODE, "brand": "B"},
        {"name": f"Гильза {CODE}", "brand": "A"},
        {"name": f"Муфта {CODE}", "brand": "A"},
    )
    assert result.members == [(0,), (1,), (2,)]


def test_oversized_bucket_skips_unbounded_comparisons():
    rows = [{"article": "001", "brand": "M", "size": str(i)} for i in range(2000)]
    result = groups(*rows)
    assert (
        len(result.members) == 2000
        and result.comparisons == 0
        and result.reasons["frequent_code"] == 1
    )


def priced(**fields):
    return {
        "supplier_name": "Поставщик",
        "supplier_id": 1,
        "supplier_article": CODE,
        "price_with_vat": None,
        "price_without_vat": None,
        "listed_price": None,
        "price_status": "numeric",
        "currency": "RUB",
        "vat_mode": "unknown",
        "price_unit": "шт",
        "price_quantity": 1,
        **fields,
    }


def test_unknown_amount_and_independent_quotes():
    listed = priced(listed_price=Decimal("1026"), currency=None)
    assert (
        quote(listed)["label"] == "Цена по прайсу"
        and quote(listed)["note"] == "Валюта и НДС не указаны"
    )
    assert quote(priced(price_status="on_request"))["label"] == "По запросу"
    assert quote(priced())["label"] == "Цена не указана"
    assert quote(priced(price_with_vat=120, price_without_vat=100))["secondary"] == 100
    gross = priced(price_with_vat=Decimal("104"), vat_mode="included")
    for changed in [
        listed,
        {**gross, "currency": "USD"},
        {**gross, "price_unit": "кг"},
        {**gross, "price_quantity": 10},
        {**gross, "vat_mode": "no_vat"},
        priced(price_without_vat=100),
    ]:
        result = Catalog.display_price({}, [gross, changed])
        assert result["price_from"] is None and len(result["display_prices"]) == 2
    result = Catalog.display_price(
        {}, [gross, {**gross, "price_with_vat": Decimal("98"), "supplier_id": 2}, gross]
    )
    assert result["price_from"] == Decimal("98") and result["supplier_count"] == 2


def test_identity_of_three_original_workbooks(settings):
    """Контрольные реальные прайсы от 3 и 8 декабря 2026 года и архивный прайс Весты."""
    archive = Path("examples/Valtec_price.xlsx")
    public = Path(os.getenv("PPC_TEST_VALTEC_PUBLICATION_FILE", ""))
    santech = Path(os.getenv("PPC_TEST_SANTECH_PUBLICATION_FILE", ""))
    if not all(p.is_file() for p in (archive, public, santech)):
        pytest.skip("Нужны три контрольные книги поставщиков")
    parser = Container(settings).import_price
    profile = json.loads(Path("tests/fixtures/valtec_profile.json").read_text(encoding="utf-8"))
    pool = {}
    selected = {"vt.051.n.05", "vt.054.n.05", "vt.277.n.04", "04013", "04017", "2102"}
    for label, path, adapter, config in (
        ("santech", santech, "santech", {}),
        ("archive", archive, "generic", profile),
        ("public", public, "generic", {}),
    ):
        book = parser.parse(
            path,
            dict(kind="xlsx", adapter=adapter, full_catalog=True, config=config),
            lambda *_: None,
        )
        for row in book.rows:
            if row["primary"]:
                key = (label, row.get("source_key") or row["values"]["ens_number"])
                pool[key] = Evidence.from_values(row["values"], label)
        del book
    for label, expected in (
        ("archive", selected - {"2102"}),
        ("public", {"vt.051.n.05", "vt.054.n.05", "vt.277.n.04"}),
    ):
        records = {k: v for k, v in pool.items() if k[0] in (label, "santech")}
        grouped = group_products(records)
        cross = {k for group in grouped.members if len({k[0] for k in group}) > 1 for k in group}
        codes = {records[k].values.get("article") for k in cross}
        assert codes.intersection(selected) == expected
        negative = [
            group
            for group in grouped.members
            if any(records[k].values.get("article") == "2102" for k in group)
        ]
        assert len(negative) >= 2 and all(len({k[0] for k in g}) == 1 for g in negative)


def test_scoped_brand_and_full_variant_evidence():
    """Полный код, вид изделия и диаметр подтверждают строку без явного бренда."""
    x = {
        "article": CODE,
        "name": "Кран водоразборный со съемным штуцером",
        "technical_characteristics": '3/4"',
    }
    y = {
        "article": CODE,
        "name": "Кран шаровой водоразборный латунь со штуцером R3/4″",
        "brand": "Марка",
    }
    z = {"name": "Водоразборный кран со штуцером 3/4 Марка " + CODE, "brand": "Марка"}
    for a, b, c in permutations((x, y, z)):
        assert groups(a, b, c).members == [(0, 1, 2)]
    for variant in ("1/2", "1/2 × 3/4", "1 3/4", "3/4 мм"):
        assert groups(x, {**z, "name": z["name"].replace("3/4", variant)}).members == [(0,), (1,)]
    assert groups(
        {**x, "name": x["name"] + " правый"}, {**z, "name": z["name"] + " левый"}
    ).members == [(0,), (1,)]
    branded = {**x, "category_path": ["Бренд: Марка"]}
    assert groups(branded, {**z, "name": z["name"].replace("3/4", "1/2")}).members == [(0,), (1,)]
    assert groups(
        {**branded, "name": x["name"] + " угловой"}, {**z, "name": z["name"] + " прямой"}
    ).members == [(0,), (1,)]
    assert groups(x, {**z, "name": "Фильтр сетчатый 3/4 " + CODE}).members == [(0,), (1,)]
    assert groups(x, {**z, "name": z["name"].replace("со штуцером", "без штуцера")}).members == [
        (0,),
        (1,),
    ]
    assert (
        Evidence.from_values({"category_path": ["Бренд: Завод А", "Муфты"]}).values["brand"]
        == "завод а"
    )
    assert "brand" not in Evidence.from_values({"category_path": ["Завод А рекомендует"]}).values
    assert groups(
        {"article": CODE, "category_path": ["Марка (бренд): Завод А"]},
        {"article": CODE, "brand": "Завод А"},
    ).members == [(0, 1)]


@pytest.mark.parametrize("written", ('1 1/2"', "1-1/2", "1‑1/2″", "1–1/2"))
def test_mixed_inch_notation_preserves_the_whole_number(written):
    first = {
        "article": CODE,
        "name": "Кран шаровой",
        "brand": "Завод",
        "technical_characteristics": '1 1/2"',
    }
    second = {"name": f"Кран шаровой {written} Завод {CODE}", "brand": "Завод"}
    assert groups(first, second).members == [(0, 1)]
    for size in ('11/2"', '1/2"', '2 1/2"'):
        assert groups({**first, "technical_characteristics": size}, second).members == [(0,), (1,)]


def test_verified_publications_of_one_card_share_a_supplier_article_in_their_titles():
    old, api, dealer = ("old", "01"), ("api", "01"), ("dealer", CODE)
    label = {"name": f"Балансировочный клапан {CODE}", "brand": "Завод"}
    records = {key: Evidence.from_values(label, key[0]) for key in (old, api)}
    records[dealer] = Evidence.from_values(
        {"brand": "Завод", "name": "Балансировочный клапан", "article": CODE}, dealer[0]
    )
    pairs = [(old, api)]
    # Без ранее подтверждённой общей карточки совпадение остаётся неоднозначным.
    assert (dealer,) in group_products(records, order_pairs=pairs).members

    def resolve(values):
        return group_products(values, order_pairs=pairs, established_order_pairs=tuple(pairs))

    assert resolve(records).members == [tuple(sorted(records))]
    different = dict(records)
    different[old] = Evidence.from_values({**label, "unit": "м"}, old[0])
    different[api] = Evidence.from_values({**label, "unit": "шт."}, api[0])
    assert (dealer,) in resolve(different).members
