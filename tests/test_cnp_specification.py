# tests/test_cnp_specification.py
"""Совместная проверка каналов подбора по контрольным строкам работающего API CNP."""

import pytest

from app.application.specification_name_matching import check_response
from app.domain.specification_article_matching import decide
from app.domain.specification_inputs import prepare
from app.domain.specification_selection import combine, name_input
from app.domain.structured_matching import evaluate


def _match(suffix, mode, *, model=None, cnp=True, power="0.37", explicit=True):
    full = f"CDM1-2FSWP{suffix}"
    caption = f"Вертикальный насос CNP {model or full} {mode}"
    row = dict(name=caption, article=full if explicit else "", brand="", unit="шт.", note="")
    facts = [
        dict(name="Артикул", value=full, unit=None),
        dict(name="Модель", value="CDM1-2", unit=None),
        dict(
            name="Температура рабочей среды",
            value="-15…+120" if suffix == "R" else "-15…+70",
            unit="°C",
        ),
        dict(name="Мощность", value=power, unit="кВт"),
    ]
    title = f"CDM вертикальные насосы, Модель CDM1-2, Артикул {full}, Мощность (кВт) {power}"
    offer = dict(id="o", name=title, brand="CNP", supplier_id="s", article=full, cnp_retail=cnp)
    card = dict(
        name=title,
        product_id="p",
        articles=[full],
        brand="CNP",
        model="CDM1-2",
        common=[],
        offer_facts=[offer],
        names=[title],
        provenance={"text_sources": [dict(offer_id="o", facts=facts)]},
    )
    row["row_id"] = 0
    proposal = dict(name="Модель", value=model or full, unit=None, evidence=caption)
    checked = check_response({"items": [dict(row_id=0, characteristics=[proposal])]}, [row])
    assert checked[0]["proposals"]
    feature = prepare(row, checked[0]["proposals"])
    cards = {"p": card}
    primary = decide(row, {full.lower(): {"p"}}, cards, feature)
    feature["article_candidates"] = feature.pop("candidates", [])
    choice, named = evaluate(*name_input(row, feature), [("p", 1.0)], cards)
    result = combine(row, feature, primary, named, choice)
    return result, feature["candidates"][0]["offers"][0]


@pytest.mark.parametrize(("suffix", "degrees"), [("R", 120), ("C", 70)])
@pytest.mark.parametrize("explicit", [True, False])
def test_full_article_in_model_is_confirmed_by_same_execution(suffix, degrees, explicit):
    chosen, check = _match(suffix, f"до +{degrees} °C, 0,37 кВт", explicit=explicit)
    assert chosen and check["accepted"] and check["match_status"] == "exact"
    assert not check["name_check"]["conflicting_characteristics"]


def test_cnp_series_limit_is_not_motor_power():
    chosen, check = _match("C", "200 кВт")
    assert not chosen and not check["accepted"]
    assert any("200" in msg and "0.37" in msg for msg in check["conflicting_characteristics"])


def test_cnp_fluid_temperature_bound_and_same_model_do_not_allow_substitution():
    chosen, check = _match("C", "до +120 °С")
    assert not chosen and any("120" in msg for msg in check["conflicting_characteristics"])
    chosen, check = _match("C", "0,37 кВт", model="CDM1-2FSWPR")
    assert not chosen and not check["accepted"]


def test_unrelated_source_retains_model_check():
    chosen, check = _match("R", "0,37 кВт", cnp=False)
    assert not chosen and any("Модель" in msg for msg in check["conflicting_characteristics"])


@pytest.mark.parametrize(
    ("flange", "agrees"),
    [("PN6/PN10", True), ("PN10/PN6", False), ("PN6/PN16", False), ("PN6", False)],
)
def test_adapter_dual_flange_is_one_ordered_mark(flange, agrees):
    row = dict(
        name=f"Адаптер CNP {flange} DN80 Тип2 ADP80T2",
        article="ADP80T2",
        unit="шт.",
        brand="CNP",
        note="",
    )
    title = "Принадлежности для насосов WQ, Адаптер PN6/PN10 DN80 Тип2, Артикул ADP80T2"
    offer = dict(
        id="o", name=title, brand="CNP", supplier_id="s", article="ADP80T2", cnp_retail=True
    )
    card = dict(
        name=title,
        product_id="p",
        articles=["ADP80T2"],
        brand="CNP",
        common=[],
        offer_facts=[offer],
        names=[title],
        provenance={},
    )
    feature = prepare(row, [])
    primary = decide(row, {"adp80t2": {"p"}}, {"p": card}, feature)
    assert bool(primary) is agrees
    _, named = evaluate(*name_input(row, feature), [("p", 1.0)], {"p": card})
    conflicts = named[0]["offers"][0]["conflicting_characteristics"]
    assert bool(conflicts) is not agrees
