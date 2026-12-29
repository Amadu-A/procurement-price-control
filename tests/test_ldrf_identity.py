# tests/test_ldrf_identity.py
"""Исполнение, собственные доказательства и охрана ранее связанных предложений ЛД."""

from uuid import uuid4

import pytest

from app.domain.catalog_characteristics import compose, raw_parameters
from app.domain.catalog_characteristics_extractor import (
    catalog_row,
    context,
    current,
    prepare,
    source_record,
    validate,
)
from app.domain.catalog_enrichment import merge_text_sources
from app.domain.ldrf_identity import technical_parameters
from app.domain.product_identity import Evidence, conflict, group_products, known
from app.infrastructure.database.enrichment_inputs import build_item
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.product_identity import Item, make_plan
from app.infrastructure.database.source_conflicts import incoming_row

TITLE = "Кран шаровой КШЦФР из стали 12Х18Н10Т Ду150/125 Ру2,5МПа с редуктором"
CODE = "11111509251RGLD000000000"
PARAMS = [
    {"name": "Тип продукта", "value": "Кран шаровой"},
    {"name": "Серия", "value": "LD"},
    {"name": "Рабочая среда", "value": "Газ"},
]


def source():
    return dict(id=uuid4(), supplier_id=uuid4(), adapter="ldrf", config={"parser": "ldrf"})


def incoming(src, name=TITLE, article=CODE, params=PARAMS):
    row = dict(values=dict(name=name, article=article, brand="LD"), raw=dict(param=params))
    return incoming_row(src, "101", row)


def test_ldrf_publication_and_text_facts():
    src = source()
    _, facts, _ = incoming(src)
    assert known(facts) == facts
    assert facts["_ldrf_dn"] == "150" and facts["_ldrf_dn2"] == "125"
    assert facts["_ldrf_pn"] == "25"
    raw = dict(ldrf=True, param=PARAMS, wholesale_price="100", warehouses=["Москва"])
    row = dict(
        name=TITLE,
        article=CODE,
        mpn=None,
        brand="LD",
        manufacturer=None,
        category=[],
        raw=raw,
        ldrf=True,
    )
    item = build_item(row)
    assert (
        item["hash"]
        == build_item(dict(row, raw=dict(raw, wholesale_price="120", warehouses=[])))["hash"]
    )
    assert item["hash"] != build_item(dict(row, name=TITLE.replace("125", "100")))["hash"]
    model_input = catalog_row(1, item["fields"])
    assert context(model_input)["supplied"] == ["Рабочая среда", "Серия", "Тип продукта"]
    assert "Москва" not in str(context(model_input)) and "100" not in str(context(model_input))
    result = prepare(model_input, item, "shared-vlm")
    assert result and result["mode"] == "rules"
    assert all(f["evidence"] in TITLE and f["origin"] == "rule" for f in result["facts"])
    structured = compose(
        [dict(offer_id=uuid4(), source_id=src["id"], raw=raw, origin="file", title=TITLE)], {}
    )
    values, provenance = merge_text_sources(
        structured["characteristics"], structured["characteristic_provenance"], [result]
    )
    assert {(f["name"], f["value"], f["unit"]) for f in values} == {
        ("Тип продукта", "Кран шаровой", None),
        ("Серия", "LD", None),
        ("Рабочая среда", "Газ", None),
        ("Условный проход", "150/125", None),
        ("Номинальное давление", "2,5", "МПа"),
        ("Марка стали", "12Х18Н10Т", None),
        ("Тип управления", "редуктор", None),
    }
    assert provenance["text_sources"] == [result]


def test_ldrf_commercial_changes_reuse_completed_extraction():
    row = dict(
        name=TITLE,
        article=CODE,
        mpn=None,
        brand="LD",
        manufacturer=None,
        category=None,
        ldrf=True,
        offer_id=uuid4(),
        source_id=uuid4(),
        supplier_id=uuid4(),
        raw=dict(param=PARAMS, price="12", warehouseStocks=[dict(availableQuantity=15)]),
    )
    item = build_item(row)
    parsed = prepare(catalog_row(0, item["fields"]), item, "shared-vlm")
    saved = source_record(item, parsed, "shared-vlm", "2026-12-29")
    for stocks in ([], [dict(availableQuantity=5)]):
        raw = dict(row["raw"], warehouseStocks=stocks, price="15")
        changed = build_item(dict(row, ex=saved, version_id=uuid4(), raw=raw))
        assert current(changed) and changed["previous"] == saved
    raw = dict(row["raw"], param=[*PARAMS, dict(name="Присоединение", value="Фланец")])
    assert not current(build_item(dict(row, ex=saved, raw=raw)))


@pytest.mark.parametrize(
    "title,params,reason",
    [
        ("КШЦФР Ду150/100", [], "ldrf_dn2"),
        ("КШЦФР DN 125 / 150", [], "ldrf_dn"),
        ("КШЦФР PN25", [], None),
        ("КШЦФР Ру2,55МПа", [], "ldrf_pn"),
        ("КШЦФР", [dict(name="PN", value="2,50", unit="МПа")], None),
        ("КШЦФР", [dict(name="PN", value="Ру2500 кПа")], None),
        ("КШЦФР", [dict(name="PN", value="Ру2505 кПа")], "ldrf_pn"),
        ("КШЦФР", [dict(name="Ду", value="150/100")], "ldrf_dn2"),
        ("КШЦФР", [dict(name="DN", value="Ду150/100 мм")], "ldrf_dn2"),
        ("КШЦФР", [dict(name="Второй условный проход", value="100")], "ldrf_dn2"),
        ("КШЦФР", [dict(name="Рабочее давление", value="4", unit="МПа")], None),
        ("КШЦФР", [dict(name="Предельное рабочее давление", value="4", unit="МПа")], None),
        ("КШЦФР", [dict(name="Рабочая среда", value="Вода")], "ldrf_medium"),
        ("КШЦФР", [dict(name="Цвет", value="Красный")], None),
        ("КШЦФР из стали 09Г2С", [], "ldrf_steel"),
        ("КШЦФР с электроприводом", [], "ldrf_control"),
    ],
)
def test_ldrf_conflicts_only_against_confirmed_roles(title, params, reason):
    _, facts, _ = incoming(source())
    own = Evidence.from_values(facts, 1)
    peer = Evidence.from_values(
        dict(ldrf_peer=True, brand="LD", article=CODE, name=title, param=params), 2
    )
    assert conflict(own, peer) == conflict(peer, own) == reason
    assert len(group_products({1: own, 2: peer}).members) == (2 if reason else 1)


def test_ldrf_grade_is_additional_evidence():
    def elbow(material, direct):
        return Evidence.from_values(
            dict(
                name="Угольник латунный DN15 ВР/ВР",
                brand="LD",
                article="LD.65.512.15",
                ldrf=direct,
                ldrf_peer=not direct,
                param=[dict(name="Материал корпуса", value=material)],
            ),
            1 if direct else 2,
        )

    own = elbow("Латунь ЛС59-1", True)
    peer = elbow("Латунь", False)
    assert conflict(own, peer) is None and conflict(peer, own) is None
    assert len(group_products({1: own, 2: peer}).members) == 1
    for different in ("Латунь Л63", "Сталь 20", "Латунь ЛС59-2"):
        assert conflict(own, elbow(different, False)) == "ldrf_body"


def test_ldrf_complementary_technical_labels():
    _, facts, _ = incoming(source(), params=[dict(name="Управление", value="Ручное с редуктором")])
    assert facts["_ldrf_control"] == "редуктор"
    _, facts, _ = incoming(
        source(),
        name="Тройник ВР/НР/ВР",
        params=[dict(name="Тип резьбы", value="Внутренняя/Наружная")],
    )
    assert facts["_ldrf_thread"] == "вр/нр/вр"


def test_ldrf_incompatible_api_and_name():
    params = [*PARAMS, dict(name="Ду", value="150/100"), dict(name="PN", value="25")]
    _, facts, _ = incoming(source(), params=params)
    assert facts["_ldrf_conflict"] == "dn2"
    assert len(list(raw_parameters(dict(param=params)))) == len(params)
    assert conflict(Evidence.from_values(facts), Evidence.from_values(dict(name=TITLE))) == (
        "ldrf_conflict_dn2"
    )


def test_ldrf_technical_only_and_max_pressure_is_an_independent_role():
    params = [
        *PARAMS,
        dict(name="МОЦ", value="500"),
        dict(name="Остатки на складах", value="12"),
        dict(name="Складная ручка", value="Да"),
        dict(name="Предельное рабочее давление", unit="МПа", value="4"),
    ]
    assert list(raw_parameters(dict(ldrf=True, param=params)))[3:] == [
        ("Складная ручка", "Да", ""),
        ("Предельное рабочее давление", "4", "МПа"),
    ]
    _, facts, _ = incoming(source(), params=params)
    assert facts["_ldrf_max_pressure"] == "40 бар" and facts["_ldrf_pn"] == "25"
    assert "_ldrf_conflict" not in facts
    peer = Evidence.from_values(
        dict(
            ldrf_peer=True,
            param=[dict(name="Максимальное рабочее давление", value="25", unit="бар")],
        )
    )
    assert conflict(Evidence.from_values(facts), peer) == "ldrf_max_pressure"


def test_ldrf_unresolved_range_waits_for_current_model_and_reuses_result():
    title = "Кран регулирующий Ру2,5–4 МПа"
    _, facts, _ = incoming(source(), name=title)
    peer = dict(name="Кран регулирующий", article=CODE, brand="LD")
    assert conflict(Evidence.from_values(facts), Evidence.from_values(peer)) == (
        "ldrf_unresolved_parameters"
    )
    fields = dict(
        name=title,
        article=CODE,
        mpn=None,
        brand="LD",
        manufacturer=None,
        category=None,
        ldrf=True,
        raw={"param": PARAMS, "description": "100 руб."},
    )
    item = build_item(fields)
    row = catalog_row(1, item["fields"])
    assert "руб." not in str(context(row))
    assert prepare(row, item, "shared-vlm") is None
    result = validate(
        row,
        item,
        [dict(name="Марка стали", value="Ст.20", unit=None, evidence="Ст.20")],
        "shared-vlm",
    )
    assert not any(f["value"] == "Ст.20" for f in result["facts"])
    old = source_record(item, result, "shared-vlm", "2026-12-29")
    changed = build_item(dict(fields, ex=old, raw=dict(param=PARAMS, warehouseStocks=[])))
    assert prepare(row, changed, "shared-vlm")["mode"] == "cached"


def test_ldrf_pressure_evidence_in_different_units_is_not_a_conflict():
    params = [*PARAMS, dict(name="PN", value="25")]
    item = build_item(
        dict(
            name=TITLE,
            article=CODE,
            mpn=None,
            brand="LD",
            manufacturer=None,
            category=None,
            ldrf=True,
            raw=dict(param=params),
        )
    )
    result = prepare(catalog_row(1, item["fields"]), item, "shared-vlm")
    pressure = next(f for f in result["facts"] if f["name"] == "Номинальное давление")
    assert pressure["usage"] == ["search"] and pressure["evidence"] == "Ру2,5МПа"
    _, metadata = merge_text_sources(
        [dict(name="Номинальное давление", value="25", unit=None)], {"sources": []}, [result]
    )
    assert metadata["text_conflicts"] == []


@pytest.mark.parametrize("separate", [False, True])
def test_ldrf_does_not_move_incumbents(separate):
    src = source()
    article = "LD.65.512.15"
    name = "Угольник DN15 ВР/ВР латунь"
    first, second = uuid4(), uuid4()
    current = uuid4()
    other = uuid4() if separate else current
    existing = {
        (first, "A"): Item(current, uuid4(), first, dict(name=name, brand="LD", article=article)),
        (second, "B"): Item(
            other, uuid4(), second, dict(name=name + " " + article, brand="ЛД Прайд")
        ),
    }
    cards = {pid: dict(name=name, attributes={}, created_at=1) for pid in (current, other)}
    row = incoming(
        src,
        'Угол 90 гр LD Pride DN15 (1/2") ВР/ВР латунь',
        article,
        [
            dict(name="Номинальный диаметр, DN", value="15"),
            dict(name="Тип резьбы", value="Внутренняя"),
        ],
    )
    assert row[1]["_ldrf_thread"] == "вр" and "_ldrf_conflict" not in row[1]
    plan = make_plan(cards, existing, [row], src, {}, {}, set(), set(), [])
    assert not plan.moves and not plan.redirects
    assert plan.targets[first, "A"] == current and plan.targets[second, "B"] == other
    if separate:
        assert plan.targets[row[0]] not in cards
        assert row[2]["_identity"]["_ldrf_reason"] == "ambiguous_existing"
    else:
        assert plan.targets[row[0]] == current


def test_ldrf_reassigned_sku_cannot_replace_the_previous_product():
    src = source()
    key, old, _ = incoming(src)
    pid = uuid4()
    cards = {pid: dict(name=TITLE, attributes={}, created_at=1)}
    entries = {key: Item(pid, uuid4(), src["supplier_id"], old)}
    with pytest.raises(Conflict, match="ЛД"):
        make_plan(
            cards, entries, [incoming(src, article=CODE + "1")], src, {}, {}, set(), set(), []
        )


@pytest.mark.parametrize("code", [CODE, "LD.65.512.15"])
def test_ldrf_duplicate_sku_quarantine_is_persistent_and_transitive(code):
    src = source()
    peer_id, peer_source = uuid4(), uuid4()
    values = dict(name="Одинаковое описание " + code, article=code, mpn=code, brand="LD")
    cards = {peer_id: dict(name=values["name"], attributes={}, created_at=1)}
    peer_key = peer_source, "Z"
    entries = {peer_key: Item(peer_id, uuid4(), uuid4(), values)}
    rows = [
        incoming_row(src, key, dict(values=values, raw=dict(ldrf_ambiguous_sku=True, param=[])))
        for key in ("1", "2")
    ]
    plan = make_plan(cards, entries, rows, src, {}, {}, set(), set(), [])
    assignments = {k: plan.targets[k] for k, _, _ in rows}
    assert len(set(assignments.values()) | {peer_id}) == 3
    for key, _, row in rows:
        assert row["_identity"]["_ldrf_reason"] == "duplicate_product_sku"
        entries[key] = Item(assignments[key], uuid4(), src["supplier_id"], known(row["_identity"]))
        cards[assignments[key]] = dict(name=values["name"], attributes={}, created_at=2)
    repeat = incoming_row(src, "1", dict(values=values, raw=dict(param=[])))
    newer = make_plan(cards, entries, [repeat], src, {}, {}, set(), set(), [])
    assert newer.targets[repeat[0]] == assignments[repeat[0]]
    assert repeat[2]["_identity"]["_ldrf_reason"] == "duplicate_product_sku"
    assert not newer.moves and not newer.redirects and not newer.changed


def test_ldrf_new_duplicate_does_not_detach_an_old_incumbent():
    src = source()
    peer_id, peer_source = uuid4(), uuid4()
    key, old, _ = incoming(src)
    cards = {peer_id: dict(name=TITLE, attributes={}, created_at=1)}
    entries = {
        key: Item(peer_id, uuid4(), src["supplier_id"], old),
        (peer_source, "peer"): Item(
            peer_id, uuid4(), uuid4(), dict(name=TITLE, article=CODE, brand="LD")
        ),
    }
    rows = [
        incoming_row(
            src,
            ident,
            dict(
                values=dict(name=TITLE, article=CODE, brand="LD"),
                raw=dict(param=PARAMS, ldrf_ambiguous_sku=True),
            ),
        )
        for ident in ("101", "102")
    ]
    result = make_plan(cards, entries, rows, src, {}, {}, set(), set(), [])
    assert result.targets[key] == peer_id and result.targets[rows[1][0]] != peer_id
    assert not result.moves and not result.redirects


@pytest.mark.parametrize("suffix", ["", " GAS", " W/R"])
def test_ldrf_valve_suffix_preserves_past_decisions(suffix):
    main = "LD 47.122.2.50.M02"
    base = "Кран шаровой латунный LD Pride 47.50.В-Н.Р с биркой "
    src = source()
    _, raw, _ = incoming(src, "Кран шаровой LD Pride", main + suffix, [])
    own = Evidence.from_values(raw, src["id"])
    rows = {"direct": own}
    for pos, variant in enumerate(("", " GAS", " W/R")):
        peer = Evidence.from_values(
            dict(name=base + main + variant, article="47.50.В-Н.Р", brand="LD"), pos
        )
        assert bool(conflict(own, peer)) == (suffix != variant)
        rows[str(pos)] = peer
    if suffix:
        assert conflict(own, rows["0"]) == "ldrf_valve_variant"
    groups = group_products(rows)
    direct = next(g for g in groups.members if "direct" in g)
    assert set(direct) <= {"direct", str(("", " GAS", " W/R").index(suffix))}


def test_ldrf_catalog_code_cannot_override_a_proven_gas_conflict():
    code = "LD 47.122.2.50.M02"
    _, raw, _ = incoming(
        source(),
        "Кран шаровой LD Pride",
        code,
        [dict(name="Рабочая среда", value="Газ")],
    )
    existing = Evidence.from_values(
        dict(name="Кран шаровой LD Pride с биркой " + code, brand="LD"),
        2,
    )
    assert existing.values.get("ld_medium") == "нет"
    assert conflict(Evidence.from_values(raw, 1), existing) == "ldrf_valve_medium"


def test_ldrf_real_parameter_labels_and_repeated_medium():
    props = [
        *PARAMS,
        dict(name="Номинальное давление, МПа", value="2,5"),
        dict(name="Номинальный диаметр, DN", value="150"),
        dict(name="Управление", value="Редуктор"),
        dict(name="Кратность заказа", value="5"),
        dict(name="Сайт", value="https://example.org"),
        dict(name="Паспорт", value="https://example.org/file.pdf"),
        *[dict(name="Среда", value=str(i)) for i in range(170)],
    ]
    params = technical_parameters(props)
    assert len(params) == 6 and len(props) == 179
    _, facts, _ = incoming(source(), params=params)
    assert "_ldrf_conflict" not in facts
    assert facts["_ldrf_medium"] == "газ" and facts["_ldrf_pn"] == "25"
    raw = dict(ldrf=True, param=params, ldrf_first_dn=facts["_ldrf_dn"])
    item = build_item(
        dict(
            name=TITLE,
            article=CODE,
            mpn=None,
            brand="LD",
            manufacturer=None,
            category=None,
            ldrf=True,
            raw=raw,
        )
    )
    result = prepare(catalog_row(1, item["fields"]), item, "shared-vlm")
    assert result
    structured = compose(
        [dict(offer_id=uuid4(), source_id=uuid4(), raw=raw, origin="file", title=TITLE)], {}
    )
    values, meta = merge_text_sources(
        structured["characteristics"], structured["characteristic_provenance"], [result]
    )
    fields = {f["name"]: f["value"] for f in values}
    assert fields["Условный проход"] == "150/125" and fields["Первый условный проход"] == "150"
    assert not meta["text_conflicts"]
