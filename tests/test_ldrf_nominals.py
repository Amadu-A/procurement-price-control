# tests/test_ldrf_nominals.py
"""Сверка Ру в полном наименовании ЛД с характеристикой из API."""

import pytest

from app.domain.specification_evidence import interpreted
from app.domain.specification_inputs import prepare
from app.domain.structured_matching import assess

PN = "Номинальное давление"


@pytest.mark.parametrize(
    ("literal", "value"),
    [
        ("Ру4,0МПа", "40"),
        ("PN2.5 MPa", "25"),
        ("Ру 1,6 МПа", "16"),
        ("Ру4МПа", "40"),
        ("Ру40 бар", "40"),
        ("PN 40bar", "40"),
        ("Ру4", "4"),
    ],
)
def test_complete_nominal(literal, value):
    name = "Кран шаровой Ду20 " + literal
    features = prepare(dict(name=name, article="", brand="", note=""), [])
    for items in (features["characteristics"], features["comparison"]["wanted"]):
        assert [(f["value"], f["evidence"]) for f in items if f["name"] == PN] == [(value, literal)]


def test_adjacent_dn_and_pn_preserve_both_values():
    name = "Кран шаровой Ду50Ру4,0МПа"
    values = {f["name"]: f["value"] for f, _ in interpreted(name, name)}
    assert values["Условный проход"] == "50"
    assert values[PN] == "40"


def test_quantity_after_dash_does_not_make_pressure_a_range():
    name = "Кран шаровой Ру4,0МПа — 2 шт."
    assert [f["value"] for f, _ in interpreted(name, name) if f["name"] == PN] == ["40"]


@pytest.mark.parametrize(
    "suffix", ["рабочее давление 4 МПа", "фланцы Ру4,0МПа", "Ру2,5–4 МПа", "Ру1,6МПа/с"]
)
def test_no_false_pn(suffix):
    name = "Кран шаровой " + suffix
    assert not any(f["name"] == PN for f, _ in interpreted(name, name))


@pytest.mark.parametrize("actual", ["40", "4", "25"])
def test_name_and_supplier_api_nominal_must_agree(actual):
    name = "Кран шаровой LD КШЦШ Gas 020.040.П/П.02. из стали 20 Ду20 Ру4,0МПа"
    row = dict(name=name, article="", brand="LD", note="")
    wanted = prepare(row, [])["comparison"]["wanted"]
    own = [dict(name=PN, value=actual, unit=None)]
    result = assess(
        row,
        wanted,
        dict(id="offer", name=name),
        [],
        own,
        set(),
        set(),
        "кран",
        False,
        article_match=True,
    )
    assert result["accepted"] is (actual == "40")
    if actual != "40":
        assert any(PN in reason for reason in result["reasons"])
