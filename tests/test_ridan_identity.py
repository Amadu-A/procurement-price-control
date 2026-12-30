# tests/test_ridan_identity.py
"""Закрепление кодов заказа Ридан с проверкой полных чужих карточек."""

import os
from uuid import UUID, uuid4

import pytest
from sqlalchemy import update

from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.product_identity import Item, make_plan
from app.infrastructure.database.schema import observations, offers, products, suppliers
from app.infrastructure.database.source_conflicts import incoming_row

if os.getenv("PPC_TEST_POSTGRES_PORT"):
    from tests.test_active_catalog import _add, _offer, _series
    from tests.test_fiztech_postgres import db as db

CODE = "009D0023R"
MODEL = "RF-101-PK75-0003-A-T4-E20-B-H"
PARAMS = [
    dict(name="Мощность", value="0,75", unit="кВт"),
    dict(name="Номинальный выходной ток", value="3", unit="А"),
    dict(name="Входное напряжение", value="3×380", unit="В"),
    dict(name="Количество полюсов", value="2"),
]


def source():
    return dict(id=uuid4(), supplier_id=uuid4(), adapter="ridan", config={"parser": "ridan"})


def drive(**fields):
    return dict(
        dict(
            name="Преобразователь частоты " + MODEL,
            article=CODE,
            mpn=CODE,
            brand="Ридан",
            model=MODEL,
        ),
        **fields,
    )


def incoming(src, key=CODE, **fields):
    return incoming_row(src, key, dict(values=drive(**fields), raw=dict(param=PARAMS)))


def previous(pid, **fields):
    return Item(pid, uuid4(), uuid4(), drive(**fields))


def plan(src, rows, peers=(), frozen=None):
    existing = {(uuid4(), str(p.offer)): p for p in peers}
    result = make_plan({}, existing, rows, src, {}, {}, set(), set(), [], frozen)
    assert not (result.moves or result.redirects or result.replaced or result.previous)
    assert not result.cards.keys() & {p.product for p in peers}
    return result


@pytest.mark.parametrize(
    ("other", "reason"),
    [
        (dict(brand="RIDAN", article="магазин", model=None), None),
        (dict(mpn=None, model=CODE, param=[dict(name="Цвет", value="зелёный")]), None),
        (dict(param=[dict(name="Мощность", value="750", unit="Вт")]), None),
        (dict(param=[dict(name="Входное напряжение", value="3 x 380", unit="В")]), None),
        (dict(param=[dict(name="Выходное напряжение", value="220", unit="В")]), None),
        (dict(brand=None, manufacturer="Ридан"), None),
        (dict(brand=None, name="Привод RIDAN"), None),
        (dict(brand="Danfoss"), "brand"),
        (dict(brand=None, name="Адаптер для Ридан"), "brand"),
        (dict(mpn="009D0023"), "mpn"),
        (dict(mpn="9D0023R"), "mpn"),
        (dict(model=MODEL + "1"), "model"),
        (dict(param=[dict(name="Мощность", value="2", unit="кВт")]), "power"),
        (
            dict(param=[dict(name="Входное напряжение", value="1×220", unit="В")]),
            "parameter:Входное напряжение",
        ),
        (
            dict(param=[dict(name="Кол-во полюсов", value="4")]),
            "parameter:Количество полюсов",
        ),
    ],
)
def test_complete_code_and_brand_with_comparable_facts(other, reason):
    src, pid = source(), uuid4()
    req = incoming(src)
    peer = previous(pid, **other)
    result = plan(src, [req], [peer])
    assert (result.targets[req[0]] == pid) is (reason is None)
    facts = req[2]["_identity"]
    assert facts["_ridan_reason"] == (reason or "exact_code_and_brand")
    assert facts["_ridan_review"][0]["offer_id"] == str(peer.offer)
    assert "param" not in facts


def test_reject_bridge_and_keep_protected_card():
    src, pid = source(), uuid4()
    for peers, frozen, reason in [
        ([previous(pid), previous(uuid4())], set(), "ambiguous_existing"),
        ([previous(pid), previous(pid, brand="Другая")], set(), "brand"),
        ([previous(pid)], {pid}, "protected_existing"),
    ]:
        req = incoming(src)
        result = plan(src, [req], peers, frozen)
        assert result.targets[req[0]] in result.cards
        assert req[2]["_identity"]["_ridan_reason"] == reason


def test_configuration_distinguishes_models_and_uncoded_rows_have_no_mpn():
    src = source()
    rows = [
        incoming(
            src,
            model,
            model=model,
            article="141R3505",
            mpn="141R3505",
            configuration_key="ridan:" + model,
        )
        for model in ("RCH18N4LC5CA", "RCH22N4LC5CA")
    ]
    rows.append(incoming(src, "no-code", article=None, mpn=None))
    result = plan(src, rows, [previous(uuid4(), article="141R3505", mpn="141R3505")])
    assert len(result.cards) == len(set(result.targets.values())) == 3
    assert result.cards[result.targets[rows[-1][0]]]["mpn"] is None
    assert rows[0][2]["_identity"]["_ridan_reason"] == "multiple_executions"


def test_repricing_and_technical_revision_preserve_uuids_and_editor_title():
    src, pid = source(), uuid4()
    req = incoming(src)
    key, values, context = req
    old = Item(pid, uuid4(), src["supplier_id"], dict(values, param=PARAMS, _ridan_reason="brand"))

    def reprice():
        return make_plan(
            {pid: {"name": "Своё название"}}, {key: old}, [req], src, {}, {}, set(), set(), []
        )

    result = reprice()
    assert result.targets == {key: pid} and not result.cards and not result.changed
    assert context["_identity"]["_ridan_reason"] == "brand"
    old.values["param"] = []
    result = reprice()
    assert result.changed == {key: pid} and not (result.cards or result.moves)
    old.values["article"] = "009D0023"
    with pytest.raises(Conflict, match="артикул"):
        reprice()


def test_new_conflict_on_previously_attached_card_is_reported_without_rebinding():
    src, pid = source(), uuid4()
    req = incoming(src)
    key, values, context = req
    entries = {
        key: Item(pid, uuid4(), src["supplier_id"], dict(values, param=PARAMS)),
        (uuid4(), CODE): previous(pid, param=[dict(name="Мощность", value="1", unit="кВт")]),
    }
    result = make_plan({}, entries, [req], src, {}, {}, set(), set(), [])
    assert result.targets == {key: pid} and not (result.moves or result.cards or result.redirects)
    assert context["_identity"]["_ridan_reason"] == "review_existing:power"


@pytest.mark.skipif(not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная PostgreSQL")
async def test_real_candidate_loading_checks_alias_in_database(db):
    app, conn = db
    seller = await _add(conn, suppliers, name="Электроника", slug=uuid4().hex)
    series = await _series(conn, seller)
    code = "RF-" + uuid4().hex
    peers = []
    for value in ("2", "4"):
        pid = await _add(
            conn, products, name="Название редактора", attributes={}, identity_key=uuid4().hex
        )
        oid = UUID(await _offer(conn, series, pid, 100, article=code))
        await conn.execute(
            update(offers)
            .where(offers.c.id == oid)
            .values(original_brand="RIDAN", original_name="Привод " + code)
        )
        await conn.execute(
            update(observations)
            .where(observations.c.offer_id == oid)
            .values(original_payload={"param": [dict(name="Кол-во полюсов", value=value)]})
        )
        peers.append(pid)
    src = source()
    req = incoming(src, code, article=code, mpn=code)
    result, old = await app.identity.plan(conn, [req], src)
    assert set(peers) <= old.keys()
    assert result.targets[req[0]] == peers[0]
    assert not (result.cards or result.redirects or result.moves)
