# tests/test_order_units.py
"""Регрессии одного тарифа в спецификации и плане закупки."""

from datetime import date
from decimal import Decimal as D

import pytest

from app.application.procurement import calculate
from app.domain.pricing import estimate
from app.domain.specification_prices import price_offer
from app.domain.specification_quantities import PriceUnavailable
from app.infrastructure.sources.kflex import KflexParser

DAY = date(2026, 12, 25)
CTX = dict(
    date=DAY,
    comparison_currency="RUB",
    tax_comparison_mode="with_vat",
    organization_guid=None,
    delivery={"A": "0"},
)


def offer(**changes):
    return (
        dict(
            product_unit="м",
            source_unit="м",
            price_unit="коробка",
            price_quantity=D(1),
            pack_quantity=D(52),
            price_with_vat=D("2293.60"),
            vat_mode="included",
            currency="RUB",
            payment_terms="Предоплата",
            discount_included=False,
            purchase_price_field="price_with_vat",
            supplier_name="Завод",
            supplier_id="A",
            offer_id="1",
            offer_version_id="v",
            price_date=DAY,
            source_terms={
                "pack_informational": True,
                "package_conversion": {"unit": "коробка", "content_unit": "м", "quantity": "52"},
            },
        )
        | changes
    )


def check(qty, unit, data, expected, rules=(), context=CTX):
    quote = price_offer({"quantity": str(qty), "unit": unit}, data, list(rules), context)
    line = estimate(D(qty), unit, data, context, list(rules))
    assert line["goods_total"] == D(quote["total"]) == D(expected)
    assert line["purchase_quantity"] == D(quote["actual_quantity"])
    assert line["supplier_quantity"] == D(quote["supplier_quantity"])
    assert line["excess_quantity"] == D(quote["excess_quantity"])
    return line


def box_book(xlsx):
    return xlsx(
        [
            [
                "номер",
                "арт",
                "Наименование",
                "Толщина",
                "Диаметр",
                "Длина",
                "Тип продукции",
                "Форма",
                "Тип",
                "Признак",
                "Упак",
                "Ед. изм.",
                "Кратность",
                "K-FLEX новый прайс 01.01.2026 с НДС",
            ],
            [
                487,
                "R06006214403",
                "Трубка K-FLEX 06х006-52 ST FRIGO",
                "006",
                "0006",
                52,
                "K-FLEX",
                "01 Трубка",
                "ST FRIGO",
                None,
                "упак",
                "кор.",
                52,
                2293.60,
            ],
        ]
    )


def test_book_box(settings, tmp_path, xlsx):
    path = tmp_path / "test.xlsx"
    path.write_bytes(box_book(xlsx))
    parsed = KflexParser(settings).parse_configured(
        path, {"original_filename": path.name}, lambda *_: None
    )
    [item] = parsed.rows
    values = item["values"]
    assert item["raw"]["row"] == 2
    assert (values["unit"], values["price_unit"]) == ("м", "коробка")
    assert (
        item["raw"]["source_terms"]["package_conversion"]
        == offer()["source_terms"]["package_conversion"]
    )
    data = offer(
        source_terms=item["raw"]["source_terms"],
        original_name=values["name"],
        catalog_parameters=item["raw"]["param"],
        source_unit=values["unit"],
        price_unit=values["price_unit"],
        price_date=parsed.price_date,
        **{
            k: D(values[k])
            for k in ("price_quantity", "pack_quantity", "price_with_vat", "listed_price")
        },
    )
    check(53, "м", data, "4587.20")


@pytest.mark.parametrize(
    ("qty", "boxes", "surplus"), [(1, 1, 51), (51, 1, 1), (52, 1, 0), (53, 2, 51), (104, 2, 0)]
)
def test_box(qty, boxes, surplus):
    p = check(qty, "м", offer(), D("2293.60") * boxes)
    assert (p["supplier_quantity"], p["supplier_unit"], p["pack_size"]) == (boxes, "коробка", 52)
    assert (p["purchase_quantity"], p["excess_quantity"]) == (52 * boxes, surplus)
    assert p["unit_price"] == D("2293.60") / 52
    assert p["source_price_quantity"] == 1 and p["source_price"] == D("2293.60")
    assert p["price_unit"] == "коробка" and p["price_basis"] == "price_with_vat"


def test_reel_cost():
    data = offer(price_unit="бухта", pack_quantity=D(200), source_terms={}, price_with_vat=D(18000))
    p = check(657, "м", data, 72000)
    assert (p["supplier_quantity"], p["purchase_quantity"], p["excess_quantity"]) == (4, 800, 143)


def test_weight_without_conversion():
    data = offer(
        product_unit="шт.",
        source_unit="шт.",
        price_unit="кг",
        pack_quantity=D(1),
        price_with_vat=D(100),
        source_terms={},
    )
    p = estimate(D(2), "шт.", data, CTX, [])
    assert p["goods_total"] is None
    assert p["unit_price"] is p["goods_comparison"] is p["excess_quantity"] is None
    assert p["source_price"] == 100 and p["price_unit"] == "кг"
    assert p["missing"]
    with pytest.raises(PriceUnavailable):
        price_offer(dict(quantity="2", unit="шт."), data, [], CTX)


def test_payment_does_not_change_goods():
    p = estimate(D(52), "м", offer(payment_terms=None), CTX, [])
    assert p["goods_total"] == D("2293.60")
    assert p["missing"] == ["Условия оплаты не указаны"]


@pytest.mark.parametrize(
    ("basis", "pack", "amount", "expected"),
    [(100, 100, 1000, 2000), (1, 20, 240, 1440), (20, 20, 240, 1440)],
)
def test_legacy_and_price_per_pack(basis, pack, amount, expected):
    data = offer(
        source_terms={},
        price_unit="упаковка",
        price_quantity=D(basis),
        source_unit="шт.",
        product_unit="м",
        pack_quantity=D(pack),
        price_with_vat=D(amount),
    )
    line = check(120, "штука", data, expected)
    assert line["purchase_quantity"] == (200 if pack == 100 else 120)
    assert line["supplier_quantity"] == (2 if pack == 100 else 6)
    assert line["source_price_quantity"] == basis
    assert line["conversion"]["price_bases"] == line["supplier_quantity"]
    reverse = check(2, "уп.", data, amount * 2)
    assert reverse["purchase_quantity"] == 2


def test_separate_meter_and_price_basis():
    data = offer(price_unit="пог. м", price_with_vat=D("44.10"))
    p = check(53, "м", data, "2337.30")
    assert p["supplier_quantity"] == 53 and p["excess_quantity"] == 0 and p["supplier_unit"] == "м"
    p = check(53, "м", offer(price_quantity=D(2)), "2293.60")
    assert p["conversion"]["price_bases"] == 1
    pieces = offer(
        price_unit="шт",
        price_quantity=D(100),
        pack_quantity=None,
        order_increment=D(1),
        product_unit="шт",
        source_unit="шт",
        price_with_vat=D(1000),
        source_terms={},
    )
    assert check(120, "шт.", pieces, 1200)["purchase_quantity"] == 120
    assert (
        check(3, "шт.", dict(pieces, price_quantity=D(3), price_with_vat=D(100)), 100)["unit_price"]
        == D(100) / 3
    )


def test_minimum_and_stock_in_tariff_units():
    data = offer(minimum_order_quantity=D(3), order_increment=D(2), available_quantity=D(4))
    p = check(53, "п.м.", data, "9174.40")
    assert (p["supplier_quantity"], p["purchase_quantity"], p["excess_quantity"]) == (4, 208, 155)
    assert not p["missing"]
    low = dict(data, available_quantity=D(3))
    assert "Недостаточно доступного количества" in estimate(D(53), "м", low, CTX, [])["missing"]
    with pytest.raises(PriceUnavailable, match="Остатка"):
        price_offer(dict(quantity="53", unit="м"), low, [], CTX)
    per_m = offer(
        price_unit="м",
        price_with_vat=D("44.1"),
        minimum_order_quantity=D("2.5"),
        order_increment=D("0.3"),
    )
    assert check("2.3", "м", per_m, "119.07")["purchase_quantity"] == D("2.7")


@pytest.mark.parametrize(
    "changes",
    [
        dict(price_quantity=D(0)),
        dict(price_quantity=None),
        dict(price_quantity=-1),
        dict(price_unit=None),
        dict(order_increment=-1),
        dict(pack_quantity=53),
        dict(source_terms={"pack_informational": True}, pack_quantity=None),
        dict(
            source_terms={},
            pack_quantity=None,
            catalog_parameters=[{"name": "Длина упаковки", "value": "52", "unit": "м"}],
        ),
    ],
)
def test_unconfirmed_conversion(changes):
    p = estimate(D(53), "м", offer(**changes), CTX, [])
    assert p["missing"] and p["source_price"] == D("2293.60")
    assert p["purchase_quantity"] is p["goods_total"] is p["unit_price"] is None


def test_documented_price_and_cut_length():
    data = offer(
        price_unit="м²",
        price_with_vat=D(20),
        listed_price=D(20),
        pack_quantity=D("2.4"),
        product_unit="м²",
        source_unit="м²",
        source_terms={
            "pack_informational": True,
            "package_conversion": {
                "unit": "упак.",
                "content_unit": "м²",
                "quantity": "2.4",
                "price": "45",
            },
        },
    )
    p = check(2, "упак", data, 90)
    assert p["supplier_quantity"] == p["purchase_quantity"] == 2
    assert p["conversion"]["tariff_quantity"] == D("4.8")
    assert check("1.2", "м2", data, 24)["supplier_quantity"] == D("1.2")
    cut = offer(
        price_unit="штука",
        price_with_vat=D(25),
        pack_quantity=None,
        source_terms={},
        original_name="DIN-рейка",
        catalog_parameters=[dict(name="Длина рейки", unit="мм", value="1500")],
    )
    p = check("2.2", "м", cut, 50)
    assert p["supplier_quantity"] == 2 and p["purchase_quantity"] == 3
    piece = offer(
        price_unit="м",
        source_terms=dict(piece_length_m="2.5", pack_informational=True),
        price_with_vat=D(30),
        order_increment=D(2),
    )
    p = check(3, "шт.", piece, 300)
    assert p["supplier_quantity"] == 4 and p["conversion"]["tariff_quantity"] == 10


def discount(kind="percentage", value=10, **extra):
    return dict(
        id="1",
        discount_type=kind,
        discount_value=D(value),
        priority=1,
        enabled=True,
        agreement_enabled=True,
        whole_supplier=True,
        scopes=[],
        stacking_mode="exclusive",
        **extra,
    )


@pytest.mark.parametrize(
    ("rule", "total"),
    [
        (discount(), "4128.48"),
        (discount("fixed_price", 2000), "4000"),
        (discount("fixed_amount", 100), "4487.20"),
        (discount(min_quantity=3), "4587.20"),
        (discount(min_quantity=2), "4128.48"),
    ],
)
def test_discounts_are_applied_once(rule, total):
    data = offer(vat_by_field={"contract_price": {"vat_mode": "included"}})
    check(53, "м", data, total, [rule])
    check(53, "м", offer(discount_included=True), "4587.20", [discount()])


def allocation(key, quantity, **changes):
    return (
        dict(
            offer(),
            item_id=key,
            allocation_id=key,
            external_line_id=key,
            product_id="shared",
            original_name="Трубка",
            allocated_quantity=D(quantity),
            unit_code="м",
            excess_confirmed=True,
            match_status="exact",
            supplier_onec_guid="seller",
            onec_guid="product",
            onec_characteristic_guid=None,
            source_type="price_list",
            delivery_terms="Доставка",
        )
        | changes
    )


def test_group_threshold_delivery_and_incompatible_line():
    ctx = dict(CTX, delivery_rule="proportional_goods", delivery={"A": "90"})
    rows = [allocation("a", 53), allocation("b", 52)]
    rules = {"A": [discount(min_amount=D(6800), amount_basis="supplier_total")]}
    [plan] = calculate(rows, rules, ctx)["plans"]
    assert D(plan["goods_total"]) == D("6192.72") and D(plan["comparison_total"]) == D("6282.72")
    assert [D(x["delivery_amount"]) for x in plan["lines"]] == [60, 30]
    invalid = allocation(
        "c", 2, price_unit="кг", unit_code="шт.", source_terms={}, pack_quantity=None
    )
    [plan] = calculate([*rows, invalid], rules, ctx)["plans"]
    assert plan["goods_total"] is plan["comparison_total"] is None
    assert D(plan["lines"][0]["goods_total"]) == D("4587.20")
    assert plan["lines"][-1]["goods_total"] is plan["lines"][-1]["comparison_total"] is None
    assert plan["lines"][-1]["missing"]


def test_two_sellers_do_not_share_pack():
    other = allocation(
        "b", 53, supplier_id="B", pack_quantity=D(10), price_with_vat=D(250), source_terms={}
    )
    first, second = calculate(
        [allocation("a", 53), other], {}, dict(CTX, delivery={"A": "0", "B": "0"})
    )["plans"]
    assert [D(x["goods_total"]) for x in (first, second)] == [D("4587.20"), 1500]
    assert [D(x["lines"][0]["supplier_quantity"]) for x in (first, second)] == [2, 6]


async def test_adl_tier_in_units_of_selected_tariff():
    from app.domain.pricing import plan_units
    from app.infrastructure.database.catalog import CurrentPrices
    from tests.test_adl_pricing import _BASE, _CONTEXT, _RATE, _SPECIAL

    for measure, limit, price, qty in (("коробка", "2", "200", 2), ("м", "2", "1801800", 104)):
        conditions = dict(
            adl=True,
            base=dict(_BASE, unit=measure),
            promos=[dict(_SPECIAL, net="100", unit=measure, quantity=limit)],
        )
        data = offer(
            price_unit=measure,
            source_terms=conditions,
            price_with_vat=None,
            price_without_vat=None,
            vat_mode="excluded",
            purchase_price_field="retail_price",
        )
        units = plan_units(D(53), "м", data)
        assert units.tariff_quantity == qty
        evaluated = await CurrentPrices(None, _RATE).current(data, quantity=units.tariff_quantity)
        check(53, "м", evaluated, price, context=_CONTEXT)


def test_informational_package_with_explicit_box_tariff():
    p = check(53, "м", offer(source_terms=dict(pack_informational=True)), "4587.20")
    assert p["supplier_unit"] == "коробка" and p["supplier_quantity"] == 2
    pieces = offer(
        source_terms={},
        price_unit="шт.",
        source_unit="шт.",
        pack_quantity=D(1),
        price_with_vat=D(80),
        product_unit="шт.",
    )
    p = check(3, "штуки", pieces, 240)
    assert p["supplier_unit"] == "шт." and p["pack_size"] is None


def test_tax_and_rate_once():
    net = offer(
        price_with_vat=None,
        price_without_vat=D(100),
        vat_mode="excluded",
        vat_rate=D(20),
        purchase_price_field="price_without_vat",
    )
    check(53, "м", net, 216, [discount()])
    p = estimate(
        D(53),
        "м",
        dict(net, currency="EUR"),
        dict(CTX, rates={"EUR": {"value": "90"}}),
        [discount()],
    )
    assert p["goods_total"] == 216 and p["goods_comparison"] == 19440


def test_monetary_agreement_uses_its_own_tax_basis():
    data = offer(
        price_with_vat=None,
        price_without_vat=D(100),
        vat_mode="excluded",
        vat_rate=D(20),
        purchase_price_field="price_without_vat",
        vat_by_field={"contract_price": dict(vat_mode="excluded", vat_rate=20)},
    )
    check(53, "м", data, 228, [discount("fixed_amount", 10)])
    check(53, "м", data, 240, [discount("fixed_price", 100)])
    net = dict(CTX, tax_comparison_mode="without_vat")
    check(53, "м", data, 190, [discount("fixed_amount", 10)], net)
    check(53, "м", data, 200, [discount("fixed_price", 100)], net)
