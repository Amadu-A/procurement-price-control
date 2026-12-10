# tests/test_structured_characteristics.py
"""Происхождение, нормализация, проверка фрагментов и изоляция предложений."""

from copy import deepcopy

import pytest

from app.application.specification_name_matching import check_response
from app.domain.catalog_characteristics import compose
from app.domain.characteristics import Dictionary, designation, dictionary
from app.domain.specification_evidence import validate_row
from app.domain.structured_matching import evaluate


def test_dictionary_and_units():
    d = dictionary()
    assert d.fact("число жил", "4") == d.fact("Количество жил", "4", "шт.")
    assert d.fact("Материал", "Стальная") == d.fact("материал", "сталь")
    assert d.fact("Сечение жилы", "0,35", "мм2") == d.fact("Сечение жилы кабеля", "0.350", "мм²")
    assert d.fact("Длина изделия", "100", "см") == d.fact("Длина", "1", "м")
    assert d.fact("Длина", "1", "дюйм") == d.fact("Длина", "25.4", "мм")
    assert d.unit("кН")[2] == 1000 * d.unit("Н")[2]
    assert d.unit("ч")[2] == 60 * d.unit("мин")[2]
    assert d.fact("ГОСТ", "5927-70") == d.fact("Стандарт", "ГОСТ 5927-70")
    assert d.fact("Стандарт", "5927-70")[0]["value"] == "5927-70"
    assert d.fact("Длина", "10", "мм²")[1]
    assert d.fact("Длина", "10-20", "м")[0]["value"] == "10-20"
    assert d.fact("Новый неизвестный параметр", "Аx12")[0]["value"] == "Аx12"
    assert designation("Axx-32") == "Axx-32"
    assert {designation(x) for x in ("4х0,35", "4x0.350", "4*0,35")} == {"4×0.35"}
    for a, b in [
        ("Длина изделия", "Длина упаковки"),
        ("Номинальное давление", "Рабочее давление"),
        ("Наружный диаметр", "Внутренний диаметр"),
    ]:
        assert d.fact(a, "1")[0]["name"] != d.fact(b, "1")[0]["name"]
    data = deepcopy(d.data)
    data["characteristics"][0]["aliases"].append(d.roles["cores"])
    with pytest.raises(ValueError, match="алиаса"):
        Dictionary(data)


def row(name):
    return dict(row_id=0, name=name, brand="", article="", note="")


def test_evidence_invented_fields_and_ids():
    r = row("Кабель КММ 4х0,35")
    proposals = [
        dict(name="Количество жил", value=v, unit=u, evidence=e)
        for v, u, e in [("6", "шт", "4х0,35"), ("4", "м", "4х0,35"), ("4", "шт", "нет в строке")]
    ]
    proposals.append(dict(name="Несуществующее имя", value="4", unit="шт", evidence="4х0,35"))
    facts, errors = validate_row(r, proposals)
    assert len(errors) == 4
    assert all(f["origin"] == "rule" for f in facts)
    assert {f["value"] for f in facts} == {"Кабель", "КММ", "4", "0.35"}
    item = dict(row_id=0, characteristics=[])
    checked = check_response({"items": [item, item, item | {"row_id": 10}]}, [r, r | {"row_id": 1}])
    assert all(x["errors"] and x["unexpected_ids"] == [10] for x in checked.values())


def snapshot(offer, params, origin="file"):
    return dict(
        offer_id=offer,
        source_id="s",
        origin=origin,
        raw=dict(param=[dict(name=n, value=v, unit=u) for n, v, u in params]),
    )


def card(name, offers, observations):
    p = compose(observations, {})
    return dict(
        name=name,
        offer_facts=[dict(id=o, name=name) for o in offers],
        common=p["characteristics"],
        provenance=p["characteristic_provenance"],
    )


@pytest.mark.parametrize(
    ("name", "good", "bad"),
    [
        ("Кабель КММ 4х0,35", "Кабель КММ 4×0.350", "Кабель КММ 2×0.35"),
        ("Кабель КММ 4х0,35", "Кабель КММ 4×0.350", "Кабель КММ 4×0.5"),
        (
            "Фланец плоский Ду200 Ру25 Ст.20",
            "Фланец плоский DN200 PN25 Ст.20",
            "Фланец плоский DN200 PN16 Ст.20",
        ),
        (
            "Фланец плоский Ду200 Ру25",
            "Фланец плоский DN200 PN25",
            "Фланец воротниковый DN200 PN25",
        ),
        ("Болт М20х80", "Болт M20×80", "Болт М20х100"),
        ("Фланец Ст.20 ГОСТ 33259-15", "Фланец Ст.20 ГОСТ 33259-15", "Фланец Ст.30 ГОСТ 33259-15"),
        ("Болт М20х80 ГОСТ 7798-70", "Болт М20×80 ГОСТ 7798-70", "Болт М20×80 ГОСТ 7805-70"),
    ],
)
def test_identity_in_one_offer(name, good, bad):
    query = row(name)
    features = {"verified": validate_row(query, [])[0]}
    choice, report = evaluate(
        query,
        features,
        [("bad", 0.99), ("ok", 0.8)],
        {"bad": card(bad, ["b"], []), "ok": card(good, ["a"], [])},
    )
    assert choice == ["ok", "name", 0.8, ["a"]]
    assert report[0]["offers"][0]["reasons"]


def test_long_vlm_evidence_preserves_material_synonym():
    source = row("Фланец стальной плоский Ду200 Ру25 Ст.20")
    proposals = [dict(name="Материал", value="сталь", unit=None, evidence=source["name"])]
    verified = validate_row(source, proposals)[0]
    option = card("Фланец плоский сталь DN200 PN25 Ст.20", ["one"], [])
    assert evaluate(source, {"verified": verified}, [("p", 0.8)], {"p": option})[0]


def test_flow_and_volume_units_do_not_confirm_a_metric_thread():
    source = row("Счетчик воды Qn=15 м3/ч, Qmax=30 м3/час, объём 10 м3")
    proposal = dict(name="Резьба", value="М3", unit=None, evidence="15 м3/ч")
    facts, errors = validate_row(source, [proposal])
    assert errors and all(f["name"] != "Резьба" for f in facts)
    assert any(f["value"] == "М3" for f in validate_row(row("Гайка М3"), [])[0])


def test_drawing_note_does_not_add_a_unit_to_nominal_diameter():
    source = row("Фланец Ду15") | {"note": "см. чертеж"}
    facts = validate_row(source, [])[0]
    offers = {"a": card("Фланец DN15", ["yes"], []), "b": card("Фланец DN20", ["no"], [])}
    choice, _ = evaluate(source, {"verified": facts}, [("b", 0.99), ("a", 0.8)], offers)
    assert choice == ["a", "name", 0.8, ["yes"]]


def test_three_way_valve_needs_explicit_confirmation():
    source = row("Кран шаровой латунный 3-х ходовой для установки манометра Ду15 Ру25 Aquasfera")
    verified = validate_row(source, [])[0]
    assert any(f["name"] == "Число ходов крана" and f["value"] == "3" for f in verified)
    base = "Кран для манометра шаровой латунь Ду15 Ру25 Aquasfera"
    good, bad = card(base + " трехходовой", ["checked"], []), card(base, ["unconfirmed"], [])
    choice, report = evaluate(
        source, {"verified": verified}, [("bad", 0.99), ("ok", 0.8)], {"ok": good, "bad": bad}
    )
    assert choice == ["ok", "name", 0.8, ["checked"]]
    assert "Число ходов крана" in str(report[0]["offers"][0]["reasons"])


def test_separate_sources_and_price_only_changes():
    first = snapshot("a", [("Материал", "сталь", "")])
    second = snapshot("b", [("Исполнение", "плоский", "")])
    metadata = compose([first, second], {})["characteristic_provenance"]
    assert compose([first | {"raw": first["raw"] | {"price": "999"}}, second], metadata) is None
    source = row("Фланец стальной плоский")
    features = {"verified": validate_row(source, [])[0]}

    def choose(observations):
        return evaluate(
            source, features, [("p", 0.99)], {"p": card("Фланец", ["a", "b"], observations)}
        )[0]

    assert not choose([first, second])
    both = snapshot("a", [("Материал", "сталь", ""), ("Исполнение", "плоский", "")])
    assert choose([both, second])[-1] == ["a"]
    conflicting = snapshot("a", [("Материал", "латунь", "")], "api")
    assert not choose([both, second, conflicting])
