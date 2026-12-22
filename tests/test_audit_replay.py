# tests/test_audit_replay.py
"""Контрольные прогоны действующего планировщика на локальных копиях строк."""

import json
from copy import deepcopy

import pytest

from app.infrastructure.database.matching_audit.proof import classify, prepare
from app.infrastructure.database.matching_audit.replay import components, replay
from tests.test_audit_proof import offer


def _row(i, card=1, supplier=1, **fields):
    return prepare(dict(offer(i, **fields), product_id=str(card), supplier_id=str(supplier)))


def test_price_change_repeat_and_new_execution():
    rows = [
        _row(1, identity={"execution": "прямой"}),
        _row(2, price=14, identity={"execution": "прямой"}),
    ]
    original = deepcopy(rows)
    verdict = classify(rows)
    assert verdict["verdict"] == "price_only"
    result = replay(rows, verdict, scenarios=True)
    assert result["decision"] == "match" and result["reproduced"]
    assert result["scenario"]["new_execution_isolated"]
    assert all(result["scenario"].values())
    assert rows == original
    json.dumps(result)


def test_same_seller_different_series_do_not_trigger_same_source_guard():
    a = _row(1)
    b = _row(2, name="Прямой клапан Z DN15 PN16")
    separate = replay([a, b], classify([a, b]))
    assert separate["decision"] == "source_variants"
    assert not separate["reproduced"]
    c = _row(2, name="Прямой клапан Z DN15 PN16", source=2)
    verdict = classify([a, c])
    linked = replay([a, c], verdict, scenarios=True)
    assert linked["decision"] == "match" and linked["reproduced"]
    assert "серий" in linked["explanation"]
    for source in (1, 2):
        other = _row(2, name="Клапан Z DN25 PN16", source=source)
        changed = replay([a, other], classify([a, other]), scenarios=True)
        assert changed["decision"] == changed["witness"]["conflict"] == "dn"
        assert not changed["reproduced"]
        assert changed["cards"] == 2


def test_components_include_transitive_connections_and_peers():
    rows = [
        _row(1),
        _row(2),
        _row(3, card=2, source=2),
        _row(4, card=3, source=3),
        _row(5, card=3, source=3),
        _row(6, card=4),
    ]
    [part] = components(reversed(rows), [["3", "2"], ["4", "3"]])
    assert {r["id"] for r in part} == {"1", "2", "3", "4", "5"}
    result = replay(part, classify(part), scenarios=True)
    assert result["projection"]["before"] == 3
    assert result["projection"]["after_strict_merge"] == 1
    assert result["projection"]["stable_on_replan"]
    with pytest.raises(KeyError):
        list(components(rows, [["1", "7"]]))


def test_ambiguous_bridge_is_not_a_chain_of_equalities():
    rows = [
        _row(1, source=1, identity={"size": "DN15"}),
        _row(2, source=2),
        _row(3, source=3, identity={"size": "DN25"}),
    ]
    result = replay(rows, classify(rows), scenarios=True)
    assert result["reasons"]["ambiguous"] == 1
    assert result["cards"] == 3
    assert result["scenario"]["reverse_same_partition"]


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ({"mpn": "X-200B"}, {"mpn": "X-200A"}),
        ({"identity": {"variant": "220 В"}}, {"identity": {"variant": "380 В"}}),
        ({"identity": {"size": "1000 мм"}}, {"identity": {"size": "1500 мм"}}),
        (
            {"identity": {"configuration_key": "adl:1"}},
            {"identity": {"configuration_key": "adl:2"}},
        ),
    ],
)
def test_separated_variants(left, right):
    rows = [_row(1, **left), _row(2, card=2, source=2, **right)]
    result = replay(rows, classify(rows))
    assert result["cards"] == 2 and result["reproduced"]


@pytest.mark.parametrize(
    ("brand", "code", "model"),
    [
        ("SHIMGE", "Q-7-100F", "Q-7-100F"),
        ("GRANDFAR", "GF-021", "GF-021"),
    ],
)
def test_pump_special_execution_guard(brand, code, model):
    a = _row(
        1,
        brand=brand,
        mpn=code,
        name=f"Насос {code}",
        article=code,
        identity={"model": model, "manufacturer": f"{brand} Group", "variant": "220 В"},
    )
    b = _row(
        2,
        source=2,
        card=2,
        brand=brand,
        mpn=None,
        name=f"Насос {brand} {code} 380 В",
        article=code,
    )
    result = replay([a, b], classify([a, b]))
    assert result["decision"] == "execution" and result["reproduced"]


def test_xotpipe_delivery_bridge_is_not_generic_mpn_match():
    rows = [
        _row(
            i,
            brand="XOTPIPE",
            mpn=None,
            article=None,
            name="Цилиндр XOTPIPE Ø80 мм",
            identity={"configuration_key": "xotpipe:test"},
            source_terms={"delivery_mode": mode},
        )
        for i, mode in enumerate(("целиком", "посегментно"))
    ]
    result = replay(rows, classify(rows), scenarios=True)
    assert result["decision"] == "xotpipe_pair" and result["reproduced"]
    assert result["scenario"]["repeat_preserves_uuid"]


def test_drive_same_seller_code_differs_in_model():
    rows = [
        _row(
            i,
            card=i,
            source=i,
            supplier=i,
            brand="VEDA",
            mpn=None,
            article="TEST-001",
            name=f"Преобразователь частоты VEDA VF-51-P10-{amps}-X-Y-Z-F",
        )
        for i, amps in enumerate(("0860", "0870"))
    ]
    result = replay(rows, classify(rows))
    assert result["decision"] == result["witness"]["conflict"] == "model"
    assert result["reproduced"]
