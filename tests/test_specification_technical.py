# tests/test_specification_technical.py
"""Регрессии по назначению, условиям, фасовке и независимости поисковых каналов."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application.specification_name_matching import SearchUnavailable, SpecificationNames
from app.domain.specification_measurements import fact, satisfies
from app.domain.specification_quantities import PriceUnavailable, order_units
from app.domain.specification_technical import assess_technical, requirements, technical_family


def check(source, offered):
    row = dict(name=source)
    family = technical_family(row)
    assert family
    return assess_technical(row, family, requirements(row, family), dict(name=offered), [])


@pytest.mark.parametrize(
    "source,accepted,rejected",
    [
        ("Рым-болт М16 DIN 580", "Рымболт DIN580 M16", "Болт М16 DIN 580"),
        ("Вольтметр цифровой KM-501", "Вольтметр KM 501", "Вольтметр KM-501-L"),
        ("Вольтметр KM-501-L", "Вольтметр KM501-L", "Вольтметр KM-501"),
        (
            "Автоматический выключатель 2P D20 Icu ≥4,5 кА",
            "Выключатель автоматический 2Р 20 А (D) 6 кА",
            "Автоматический выключатель 2P C20 10 кА",
        ),
        (
            "Выключатель автоматический 1P C10",
            "Автоматический выключатель 1p 10А С 4,5кА",
            "Автоматический выключатель 1P 16А С 10 кА",
        ),
        (
            "Кнопка Пуск зелёная Ø22 мм 1НО",
            "Кнопка зеленая ПУСК D22 мм NO",
            "Кнопка зеленая ПУСК D22 мм NC",
        ),
        ("Провод ПуГВ 0,75 мм² для цепей 12 В", "Провод ПуГВ 1x0.75 450 В", "Провод ПуГВВ 2х0,75"),
        (
            "Провод ПуГВ 1×16 жёлто-зелёный",
            "Провод ПуГВ 16 мм² зелено-желтый",
            "Провод ПуГВ 16 мм² белый",
        ),
        (
            "Короб кабельный перфорированный с крышкой 25х40 мм",
            "Кабель-канал перфорированный 25x40 мм с крышкой",
            "Крышка кабель-канала 25х40 мм",
        ),
        (
            "Рейка DIN 35×15 мм оцинкованная",
            "DIN-рейка TH35-15 оцинк.",
            "DIN-рейка 15×35 мм оцинк.",
        ),
    ],
)
def test_role(source, accepted, rejected):
    result = check(source, accepted)
    assert result["pricing_eligibility"] == "reference_only", result["reasons"]
    assert not result["order_allowed"]
    assert all(
        c["requirement"]["evidence"] and c["result"] in {"equal", "satisfied", "not_applicable"}
        for c in result["checks"]
    )
    assert check(source, rejected)["pricing_eligibility"] == "excluded"


@pytest.mark.parametrize(
    "src,part",
    [
        ("Плата кабельного ввода с сальниками", "Сальник кабельный"),
        ("Перемычка заземления ПуГВ 16 мм²", "Провод ПуГВ 1х16"),
        ("Клемма с плавкой вставкой 2 А", "Вставка плавкая 2 А"),
        ("комплектект наконечников", "Наконечник"),
        ("Автоматический выключатель 3P C25 10 кА", "Автоматический выключатель 3P C25"),
        ("Кнопка Стоп красная Ø22 мм 1НЗ", "Кнопка Стоп красная Ø22 мм"),
        ("Провод ПуГВ 1х4", "Провод ПуГВнг(А)-LS 1х4"),
        ("Рым-болт М8 DIN580", "Рым-болт М8 DIN582"),
        ("Выключатель дифференциального тока УДТ 2P ≥16 А 30 мА 230 В", "УЗО 2P 25А 100мА 230 В"),
    ],
)
def test_unknown_or_conflicting(src, part):
    assert check(src, part)["pricing_eligibility"] == "excluded"


def test_roles_and_limits():
    def roles(text):
        row = {"name": text}
        return {
            f["role"]: (f["value"], f["operator"]) for f in requirements(row, technical_family(row))
        }

    assert roles("Реле промежуточное катушка 24 В, ≥5 А")["ток контактов"] == ("5", ">=")
    assert roles("Контактор 380 В, катушка 24 В")["напряжение катушки"] == ("24", "=")
    supply = roles("Блок питания на DIN-рейку вход 100–240 В, выход 12 В, ≥4 А")
    assert supply["напряжение входа"] == ("100|240", "range")
    assert supply["напряжение выхода"] == ("12", "=")
    assert roles("Шкаф НКУ 10×20×30 см (Ш×В×Г)")["ось в"] == ("200", "=")
    assert (
        satisfies(fact("напряжение", "", "220|230", op="one_of"), fact("напряжение", "", "230"))
        == "satisfied"
    )
    assert satisfies(fact("высота", "", "20", op="~"), fact("высота", "", "21")) == "unknown"
    assert satisfies(fact("ток", "", "20"), fact("ток", "", "21")) == "conflict"


def test_block_price_requires_evidence():
    row = dict(unit="шт", quantity="3")
    offer = dict(original_name="Наклейки блок по 12 шт", price_unit="шт.", price_quantity=1)
    with pytest.raises(PriceUnavailable, match="Блок по 12"):
        order_units(row, offer)
    assert order_units(row, dict(offer, original_name="Наклейка")).quantity == 3


async def test_loss_of_vectors_preserves_text_channel():
    catalog = SimpleNamespace(
        additional_candidates=AsyncMock(return_value={"0:technical": ["p"]}),
        cards=AsyncMock(
            return_value={
                "p": dict(
                    name="Рымболт",
                    common=[],
                    provenance={},
                    offer_facts=[dict(id="o", name="Рым-болт DIN580 М12")],
                )
            }
        ),
    )
    names = SpecificationNames(
        SimpleNamespace(embed=AsyncMock(side_effect=SearchUnavailable())),
        None,
        catalog,
        SimpleNamespace(spec_embedding_batch=10, spec_top_k=12),
    )
    row = dict(row_id=0, name="Рымболт М12 DIN 580", article="", brand="", note="", unit="шт")
    cache = {"0": {"verified": [], "status": "error"}}
    await names.match([row], cache, "index")
    assert cache["0"]["vector_error"]
    assert cache["0"]["candidates"][0]["offers"][0]["pricing_eligibility"] == "reference_only"


def test_rcd_and_overcurrent_are_distinct():
    src = "Выключатель дифференциального тока УДТ 2P ≥16 А 30 мА 230 В"
    assert check(src, "УЗО 2P 25А 30мА 230В")["pricing_eligibility"] == "reference_only"
    a = "Автоматический выключатель дифференциального тока 2P B25А 30мА 230В"
    assert check(src, a)["pricing_eligibility"] == "excluded"
    b = assess_technical(
        dict(name=src),
        "УДТ",
        requirements(dict(name=src), "УДТ"),
        {"name": "Выключатель дифференциального тока 2P 25А 30мА 230В"},
        [{"name": "Модельный ряд", "value": "АВДТ-16"}],
    )
    assert b["match_status"] == "conflict"


def test_cut_length_without_package_dimensions():
    line = dict(unit="м", quantity="5")
    spec = dict(price_unit="шт.", price_quantity=1, original_name="DIN-рейка TH35-15")
    attr = dict(name="Длина рейки", value="2000", unit="мм")
    result = order_units(line, dict(spec, catalog_parameters=[attr]))
    assert (result.quantity, result.actual, result.surplus) == (3, 6, 1)
    with pytest.raises(PriceUnavailable):
        order_units(line, dict(spec, catalog_parameters=[dict(attr, name="Длина упаковки")]))
    with pytest.raises(PriceUnavailable):
        order_units(line, dict(spec, catalog_parameters=[attr, dict(attr, value="3000")]))
