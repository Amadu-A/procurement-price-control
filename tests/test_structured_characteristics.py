# tests/test_structured_characteristics.py
"""Происхождение, нормализация, проверка фрагментов и изоляция предложений."""

from copy import deepcopy

import pytest

from app.application.specification_name_matching import check_response
from app.domain.catalog_characteristics import compose
from app.domain.characteristics import Dictionary, designation, dictionary
from app.domain.specification_characteristic_matching import brand_agrees, organization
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
    assert d.fact("Длина", "10-20", "м")[0]["value"] == "10–20"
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


def test_reference_sku_observation_order_and_partial_api():
    base = snapshot(
        "order-a", [("unit", "шт", ""), ("Давление", "1.600", "бар"), ("Материал", "сталь", "")]
    )
    base.update(supplier_id="v", sku="100", reference=True, observed_at="2026-01-01")
    api = base | {
        "origin": "api",
        "observed_at": "2026-01-02",
        "raw": {
            "unit": "Штука",
            "weightAndDimensions": {"height": 82, "weight": 0.33},
            "technicalSpecifications": [dict(name="Давление", value="1.6", unit="бар")],
        },
    }
    partial = api | {"observed_at": "2026-01-03", "raw": {"weightAndDimensions": {"height": 91}}}
    other = snapshot("foreign", [("Материал", "чугун", ""), ("Форма сечения", "круг", "")]) | {
        "observed_at": "2026-01-05",
        "sku": "100",
        "supplier_id": "else",
    }
    patch = compose([other, partial, base, api], {})
    fields = {x["name"]: (x["value"], x["unit"]) for x in patch["characteristics"]}
    assert fields == {
        "Давление": ("1.6", "бар"),
        "Материал": ("сталь", None),
        "Единица измерения": ("шт", None),
        "Высота упаковки": ("91", "мм"),
        "Вес с упаковкой": ("0.33", "кг"),
    }
    assert set(patch["characteristic_provenance"]["conflicts"]) == {"Материал", "Высота упаковки"}
    assert {"Материал"} == set(patch["characteristic_provenance"]["current_conflicts"])
    assert len(patch["characteristic_provenance"]["sources"]) == 4
    assert compose([base, other, api, partial], patch["characteristic_provenance"]) is None


def test_verified_supplement_adds_only_missing_unambiguous_current_properties():
    from app.domain.catalog_characteristics import snapshot_values

    ref = snapshot("ref", [("Тип управления", "рукоятка", ""), ("Вес нетто", "4", "кг")])
    ref.update(reference=True, supplier_id="v", sku="5")
    other = snapshot("valve", [("Материал диска", "CF8", ""), ("Тип управления", "редуктор", "")])
    other.update(supplement=True, observed_at="2026-02-01")
    old = snapshot("valve", [("Материал диска", "CF3", "")])
    old.update(supplement=True, observed_at="2026-01-01")
    earlier = compose([ref, old, other | {"supplement": False}], {})
    patch = compose([ref, old, other], earlier["characteristic_provenance"])
    meta = patch["characteristic_provenance"]
    fields = patch["characteristics"]
    assert {f["name"]: f["value"] for f in fields} == {
        "Тип управления": "рукоятка",
        "Вес нетто": "4",
        "Материал диска": "CF8",
    }
    assert meta["supplement_names"] == ["Материал диска"]
    assert meta["current_conflicts"] == ["Тип управления"]
    own = {
        src["signature"][0]: {f["name"]: f["value"] for f in snapshot_values(fields, src)}
        for src in meta["sources"]
        if src["observed_at"] != "2026-01-01"
    }
    assert "Материал диска" not in own["ref"]
    assert own["valve"] == {"Материал диска": "CF8", "Тип управления": "редуктор"}
    assert compose([other, old, ref], meta) is None
    clash = snapshot("third", [("Материал диска", "CF3", "")])
    updated = compose([ref, other, clash], meta)
    assert "Материал диска" not in {f["name"] for f in updated["characteristics"]}


def test_legacy_valve_labels_collapse_only_for_equal_values_of_the_same_sku():
    from app.domain.catalog_characteristics import snapshot_values

    old = snapshot("a", [("Степень защиты", "IP67", ""), ("Материал запорного органа", "CF8", "")])
    old.update(supplement=True, observed_at="2026-01-01")
    new = snapshot("a", [("Степень защиты IP", "IP67", ""), ("Материал шара", "CF8", "")])
    new.update(supplement=True, observed_at="2026-02-01")
    patch = compose([old, new], {})
    fields = patch["characteristics"]
    assert {f["name"] for f in fields} == {"Степень защиты IP", "Материал шара"}
    meta = patch["characteristic_provenance"]
    assert {f["name"] for f in snapshot_values(fields, meta["sources"][1])} == {
        "Степень защиты",
        "Материал запорного органа",
    }
    assert compose([old, new], meta) is None
    old["raw"]["param"][0]["value"] = "IP65"
    assert len(compose([old, new], meta)["characteristics"]) == 3


def test_verified_fields_cannot_confirm_another_offer():
    reference = snapshot("ref", [("Давление", "16", "бар")]) | {"reference": True}
    supplier = snapshot("own", [("Материал", "сталь", "")]) | {"supplement": True}
    merged = card("Фланец", ["own", "ref"], [supplier, reference])
    query = row("Фланец стальной")
    features = {"verified": validate_row(query, [])[0]}
    choice, _ = evaluate(query, features, [("p", 0.9)], {"p": merged})
    assert choice[-1] == ["own"]


def test_mixed_measurements_and_distinct_designations():
    d = dictionary()
    assert d.fact("Давление", "1.600", "бар") == d.fact("Давление", "1.6", "бар")
    assert d.fact("Max рабочее давление", "0.16", "МПа") == d.fact(
        "Макс. рабочее давление", "1.6", "бар"
    )
    assert d.fact("Макс. рабочее давление", "до упора", "бар")[0]["value"] == "до упора"
    assert d.fact("Шаг резьбы", "2.500", "мм")[0]["value"] == "2.5"
    assert d.fact("Класс прочности", "04")[0]["value"] == "04"
    assert (
        d.fact("Номинальное давление", "16")[0]["name"]
        != d.fact("Макс. рабочее давление", "16", "бар")[0]["name"]
    )
    assert d.fact("Расход", "0.1", "л/м²") == d.fact("Расход", "100", "мл/м²")


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("Датчик давления выходной ток 4...20мА", ("Диапазон выходного сигнала", "4–20", "мА")),
        ("Датчик давления 0,1-1,6МРа", ("Диапазон измерения давления", "0.1–1.6", "МПа")),
        ("Прибор G=1,280-320,0 м3/час", ("Диапазон расхода", "1.28–320", "м³/ч")),
        ("Водосчётчик Qn=15 м3/ч Qmax=30 м3/ч имп. вых.", ("Максимальный расход", "30", "м³/ч")),
        ("Водосчётчик Qn=15 м3/ч Qmax=30 м3/ч имп. вых.", ("Номинальный расход", "15", "м³/ч")),
        ("Водосчётчик Qn=15 м3/ч Qmax=30 м3/ч имп. вых.", ("Импульсный выход", "да", None)),
        ("Болт М20-6gх80.88", ("Техническое обозначение", "М20-6g×80.88", None)),
        ("Гайка М20-6H.25", ("Техническое обозначение", "М20-6H.25", None)),
    ],
)
def test_quantity_evidence(source, expected):
    facts, _ = validate_row(row(source), [])
    assert expected in [(f["name"], f["value"], f["unit"]) for f in facts]


@pytest.mark.parametrize(
    ("name", "good", "bad"),
    [
        ("Провод МКШ 5х0,75", "Кабель МКШ 5x0.750", "Кабель МКШ 3x0.75"),
        ("Провод МКШ 5х0,75", "Кабель МКШ 5x0.75", "Кабель КВВГ 5x0.75"),
        ("Фланец ст.20 Ду65", "Фланец сталь 20 DN65", "Фланец Ст.09Г2С DN65"),
        ("Металлорукав РЗЦХ-18", "Рукав металлический Р3-ЦХ-18", "Металлорукав РЗ-Ц-Х-25"),
        ("Гайка М16 стандартный шаг", "Гайка М16 шаг 2 мм", "Гайка М16 шаг 2.5 мм"),
    ],
)
def test_contextual_matching(name, good, bad):
    test_identity_in_one_offer(name, good, bad)


def test_organization_roles_and_unrelated_supplier():
    assert organization("  ЗАО &laquo;Тепловизор   Пром&raquo;  ") == "тепловизор пром"
    assert brand_agrees(
        "ООО «ПУЛЬСАР-МСК»", {"name": "Счетчик Пульсар М", "manufacturer": "НПП Тепловодохран"}
    )
    assert not brand_agrees(
        "ООО «ПУЛЬСАР-МСК»", {"name": "Манометр Пульсар", "manufacturer": "Другое предприятие"}
    )
    assert not brand_agrees("ООО Альфа-МСК", {"name": "Альфа", "manufacturer": "Альфа"})


def test_pack_count_and_mass_are_distinct_and_missing_imperial_size_is_traced():
    raw = snapshot(
        "a",
        [
            ("Фасовка", "0.030", "кг"),
            ("Фасовка", "4.000", "шт"),
            ("Max размер головки", "нет", "дюйм"),
            ("Max размер головки", "22.225", "мм"),
            ("Зернистость", "60.000", ""),
            ("Зернистость", "60", ""),
        ],
    )
    patch = compose([raw], {})
    assert patch["characteristic_provenance"]["conflicts"] == []
    assert patch["characteristic_provenance"]["sources"][0]["issues"][0]["value"] == "нет"
    facts = {f["name"]: f["value"] for f in patch["characteristics"]}
    assert facts["Количество в упаковке"] == "4" and facts["Масса фасовки"] == "0.03"
    assert facts["Зернистость"] == "60"
    assert dictionary().fact("Max размер головки", "7/8", "дюйм")[0]["value"] == "22.225"


def test_equivalent_offers_keep_their_product_and_commercial_units():
    from app.application.specification_pricing import matched_products, offers_for_rows

    source = row("Металлорукав РЗЦХ-18")
    wanted = {"verified": validate_row(source, [])[0]}
    cards = {
        "first": card("Металлорукав Р3-ЦХ-18", ["a"], []),
        "second": card("Рукав металлический РЗ-Ц-Х 18", ["b"], []),
        "unrelated": card("Металлорукав РЗЦХ-25", ["c"], []),
    }
    choice, _ = evaluate(source, wanted, [(k, 0.95 - i / 20) for i, k in enumerate(cards)], cards)
    assert [pid for pid, _, _ in matched_products(choice)] == ["first", "second"]
    quotes = {
        "first": [{"offer_id": "a", "price_unit": "шт."}],
        "second": [
            {"offer_id": "b", "price_unit": "м"},
            {"offer_id": "excluded", "price_unit": "м"},
        ],
        "unrelated": [{"offer_id": "c", "price_unit": "м"}],
    }
    assert offers_for_rows({"0": choice}, quotes)["0"] == [quotes["first"][0], quotes["second"][0]]


def test_spaced_cable_mark_requires_confirmation_on_own_sku():
    source = row("Кабель ВВГнгLS 5×2,5")
    wanted = {"verified": validate_row(source, [])[0]}
    name = "Кабель ВВГ-НГ LS 5х2,5 бухта"
    candidates = {
        "match": card(name, ["a"], [snapshot("a", [("Тип", "ВВГнг(А)-LS", "")])]),
        "conflict": card(name, ["b"], [snapshot("b", [("Тип", "КВВГнг(А)-LS", "")])]),
        "category_only": card("Кабель ВВГнг(А)-LS 5х2,5", ["c"], []),
        "fire_class": card("Кабель ВВГ-НГ FRLS 5х2,5", ["d"], []),
    }
    choice, results = evaluate(source, wanted, [(k, 0.9) for k in candidates], candidates)
    assert choice[-1] == ["a"]
    assert [r["offers"][0]["accepted"] for r in results] == [True, False, False, False]


def test_shared_reference_never_overrules_different_sku_or_explicit_material():
    ref = snapshot("ref", [("Материал", "сталь", "")]) | {
        "reference": True,
        "supplier_id": "v",
        "sku": "11",
    }
    merged = card("Фланец", ["ref", "other", "foreign"], [ref])
    merged["offer_facts"] = [
        {"id": "ref", "sku": "11", "supplier_id": "v", "name": "Фланец"},
        {"id": "other", "sku": "22", "supplier_id": "v", "name": "Фланец"},
        {"id": "foreign", "supplier_id": "another", "name": "Фланец латунный"},
    ]
    source = row("Фланец стальной")
    wanted = validate_row(source, [])[0]
    choice, _ = evaluate(source, {"verified": wanted}, [("p", 0.9)], {"p": merged})
    assert choice[-1] == ["ref"]


def assess_one(query, name, fields=()):
    candidate = card(name, ["one"], [snapshot("one", fields)] if fields else [])
    choice, report = evaluate(
        query, {"verified": validate_row(query, [])[0]}, [("p", 0.8)], {"p": candidate}
    )
    decision = report[0]["offers"][0]
    assert bool(choice) == decision["accepted"]
    return decision


def test_preliminary_flange_requires_core_dimensions_and_no_conflict():
    q = row("Фланец стальной плоский Ду65 Ру16 Ст.35")
    base = "Фланец сталь плоский DN65 PN16"
    preliminary = assess_one(q, base)
    assert preliminary["match_status"] == "preliminary"
    assert preliminary["unconfirmed_characteristics"] == [
        {"name": "Марка стали", "required_value": "Ст.35", "candidate_value": None}
    ]
    assert "подтвердить Ст.35" in preliminary["technical_comment"]
    assert assess_one(q, base + " сталь 35")["match_status"] == "exact"
    assert assess_one(q, base + " Ст.20")["match_status"] == "conflict"
    assert (
        assess_one(q, base, [("Материал", "нержавеющая сталь 12Х18Н10Т", "")])["match_status"]
        == "conflict"
    )
    assert assess_one(q, base.replace("PN16", ""))["match_status"] == "insufficient"
    assert assess_one(q, base.replace("PN16", "PN25"))["match_status"] == "conflict"
    candidates = {s: card(base + " " + s, [s], []) for s in ("Альфа", "Бета")}
    result, log = evaluate(
        q, {"verified": validate_row(q, [])[0]}, [(s, 0.8) for s in candidates], candidates
    )
    assert result and all(c["offers"][0]["accepted"] for c in log)


def test_legacy_physical_values_and_literal_codes():
    from app.domain.specification_evidence import comparable

    def value(name, v, u):
        return comparable(dict(name=name, value=v, unit=u))

    assert value("Длина", "80", "мм") == value("Длина", "0.08", "м")
    assert value("Длина", "100", "см") == value("Длина", "1", "м")
    assert value("Диапазон измерения давления", "1.600–2.500", "МПа") == value(
        "Диапазон измерения давления", "16–25", "бар"
    )
    assert value("Шаг резьбы", "2.500", None) == value("Шаг резьбы", "2.5", "мм")
    assert value("Класс прочности", "04", None) != value("Класс прочности", "4", None)
    assert value("Поле допуска резьбы", "6H", None) != value("Поле допуска резьбы", "6h", None)
    assert dictionary().fact("Напряжение", "12–24 В", "В")[0]["value"] == "12–24"
    assert dictionary().fact("Напряжение", "12 кВ", "В")[1]


def test_compound_fastener_designations_and_conflicting_constructions():
    q = row("Шайба исполнение 1 класс точности А ф16мм А16.04.20 ГОСТ 11371-78")
    plain = "Плоская шайба М16 DIN 125"
    std = [("ГОСТ", "11371-78", "")]
    assert assess_one(q, plain, std)["match_status"] == "preliminary"
    assert (
        assess_one(q, plain, std + [("Внутренний диаметр", "17.5", "мм")])["match_status"]
        == "conflict"
    )
    assert (
        assess_one(q, plain, std + [("Материал", "нержавеющая сталь А2", "")])["match_status"]
        == "conflict"
    )
    assert not assess_one(q, plain + " аналог ГОСТ 11371-78")["accepted"]
    assert not assess_one(q, "Увеличенная шайба М16 DIN 9021", std)["accepted"]
    assert not assess_one(q, plain, [("ГОСТ", "6958-78/11371-78", "")])["accepted"]
    assert assess_one(q, "Шайба А16.04.20 ГОСТ 11371-78")["match_status"] == "exact"
    bolt = row("Болт с шестигранной головкой класс точности А М16-6gх70.88 ГОСТ 7798-70")
    diag = assess_one(bolt, bolt["name"])
    assert diag["match_status"] == "conflict" and "устанавливает класс В" in diag["reasons"][0]
    assert {"6g", "8.8", "0.07", "М16"} <= {f["value"] for f in validate_row(bolt, [])[0]}
    nut = row("Гайка шестигранная М20 М20-6H.25 стандартный шаг ГОСТ 5927-70")
    assert (
        next(
            f["value"] for f in validate_row(nut, [])[0] if f["name"] == "Группа материала крепежа"
        )
        == "25"
    )
    d = assess_one(
        nut,
        "Гайка шестигранная М20 ГОСТ 5927-70",
        [("Шаг резьбы", "2.500", ""), ("Покрытие", "цинк", "")],
    )
    assert "pitch" in d["confirmed_roles"] and d["match_status"] == "conflict"


def test_material_only_and_meter_range():
    q = row("Окраска опор в 2 слоя ПФ-115") | {"unit": "кг"}
    d = assess_one(q, "Эмаль ПФ-115 зеленая", [("Цвет", "зеленый", "")])
    assert d["match_status"] == "preliminary" and "стоимость материала" in d["technical_comment"]
    assert d["unconfirmed_characteristics"][0]["candidate_value"] == "зеленый"
    assert not assess_one(q, "Эмаль ПФ-116")["accepted"]
    assert not assess_one(q | {"unit": "м²"}, "Эмаль ПФ-115")["accepted"]
    assert not assess_one(q | {"name": "Окраска металла"}, "Эмаль ПФ-115")["accepted"]
    q = row("Счетчик воды Ду32 Qn=6 м3/ч Qmax=12 м3/ч 0,12-12м3/ч")
    d = assess_one(
        q,
        "Счетчик воды Ду32 Qn=6 м3/ч Qmax=12 м3/ч",
        [("Расход минимальный", "0.18", "м³/ч"), ("Расход максимальный", "12", "м³/ч")],
    )
    assert d["match_status"] == "conflict" and "0.18" in str(d["reasons"])
