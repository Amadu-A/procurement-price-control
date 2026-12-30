# tests/test_cnp_identity.py
"""Закрепление кодов CNP за исполнениями без консолидации прежних карточек."""

import os
from uuid import UUID, uuid4

import pytest
from sqlalchemy import update

from app.domain.cnp import RETAIL, SPARES
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.product_identity import Item, make_plan
from app.infrastructure.database.schema import observations, offers, products, suppliers
from app.infrastructure.database.source_conflicts import incoming_row
from tests.test_active_catalog import _add, _offer, _series
from tests.test_fiztech_postgres import db as db

COLD = "CDM1-2FSWPC"
HOT = "CDM1-2FSWPR"
MODEL = "CDM1-2"
PARAMS = [
    dict(name="Мощность", value="0.37", unit="кВт"),
    dict(name="Температура рабочей среды", value="-15…+70", unit="°C"),
    dict(name="Количество полюсов", value="2"),
    dict(name="Материал головки", value="Чугун"),
]


def source(code=RETAIL):
    return dict(id=uuid4(), supplier_id=uuid4(), adapter="cnp", config={"parser": "cnp"}, code=code)


def pump(article=COLD, **fields):
    return dict(
        dict(name="Насос CNP " + article, article=article, brand="CNP", model=MODEL), **fields
    )


def incoming(src, values, params=PARAMS):
    key = src["code"] + ":" + (values.get("article") or values["name"])
    return incoming_row(src, key, dict(values=values, raw=dict(cnp=True, param=params)))


def previous(pid, **fields):
    return Item(pid, uuid4(), uuid4(), fields)


def plan(src, incoming, peers, catalog=None, frozen=None):
    rows = {(uuid4(), str(r.offer)): r for r in peers}
    result = make_plan(catalog or {}, rows, incoming, src, {}, {}, set(), set(), [], frozen)
    assert not (result.moves or result.redirects or result.replaced or result.previous)
    return result


@pytest.mark.parametrize(
    ("params", "reason"),
    [
        ([], None),
        ([dict(name="Мощность", value="370", unit="Вт")], None),
        ([dict(name="Температура рабочей среды", value="−15…+70", unit="°C")], None),
        (
            [
                dict(name="Мощность двигателя", value="4", unit="кВт"),
                dict(name="Цвет", value="Белый"),
            ],
            None,
        ),
        ([dict(name="Материал основания", value="Сталь")], None),
        ([dict(name="Материал головки", value="Сталь")], "parameter:Материал головки"),
        ([dict(name="Мощность", value="200", unit="кВт")], "power"),
        (
            [dict(name="Температура рабочей среды", value="-15…+120", unit="°C")],
            "parameter:Температура рабочей среды",
        ),
        ([dict(name="Кол-во полюсов", value="4")], "parameter:Количество полюсов"),
    ],
)
def test_known_product_checks_aliases_and_roles_before_attaching(params, reason):
    pid, src = uuid4(), source()
    req = incoming(src, pump())
    p = plan(src, [req], [previous(pid, **pump(param=params))])
    assert (p.targets[req[0]] == pid) is (reason is None)
    assert pid not in p.cards
    assert req[2]["_identity"].get("_cnp_reason") == reason


def test_two_prices_one_execution_keep_old_card_and_distinguish_suffixes():
    src, pid = source(), uuid4()
    cold, hot = incoming(src, pump()), incoming(src, pump(HOT))
    rows = [previous(pid, **pump()), previous(pid, **pump(article="shop-code", mpn=COLD))]
    result = plan(src, [cold, hot], rows)
    assert result.targets[cold[0]] == pid
    new = result.targets[hot[0]]
    assert list(result.cards) == [new] and result.cards[new]["name"] == pump(HOT)["name"]


@pytest.mark.parametrize(
    ("foreign", "reason"),
    [
        (dict(article=COLD, brand="Aikon"), "brand"),
        (dict(article=COLD, mpn=HOT), "mpn"),
        (dict(article=HOT, name="Насос CNP " + COLD), "supplier_article"),
        (dict(article=COLD, model="CDM1-3"), "model"),
    ],
)
def test_inconsistent_old_offer_is_retained_and_refusal_explained(foreign, reason):
    src, pid = source(), uuid4()
    pump_row = incoming(src, pump())
    result = plan(src, [pump_row], [previous(pid, **pump(**foreign))])
    assert result.targets[pump_row[0]] != pid
    assert pump_row[2]["_identity"]["_cnp_reason"] == reason


def test_multiple_candidates_are_never_consolidated_and_frozen_is_respected():
    src = source()
    old = [previous(uuid4(), **pump()) for _ in range(2)]
    req = incoming(src, pump())
    result = plan(src, [req], old)
    assert req[2]["_identity"]["_cnp_reason"] == "ambiguous_existing"
    assert result.targets[req[0]] in result.cards
    req = incoming(src, pump())
    plan(src, [req], old[:1], frozen={old[0].product})
    assert req[2]["_identity"]["_cnp_reason"] == "protected_existing"


def test_repricing_never_rebinds_or_overwrites_an_edited_card():
    src = source()
    req = incoming(src, pump(listed_price="427"))
    key, values, _ = req
    pid = uuid4()
    catalog = {pid: dict(name="Ручная правка", attributes={"model": "Модель редактора"})}
    old = Item(pid, uuid4(), src["supplier_id"], dict(values, param=PARAMS))

    def reprice():
        return make_plan(catalog, {key: old}, [req], src, {}, {}, set(), set(), [])

    result = reprice()
    assert result.targets == {key: pid} and not result.cards and not result.changed
    old.values["name"] = "Ранее"
    old.values["model"] = "Уточнение"
    result = reprice()
    assert result.targets == {key: pid} and not result.cards
    old.values["article"] = HOT
    with pytest.raises(Conflict, match="артикул"):
        reprice()


def test_spares_compatibility_is_not_an_article():
    src = source(SPARES)
    req = incoming(
        src,
        dict(name="Комплект уплотнения для " + COLD, brand="CNP"),
        [dict(name="Применимость", value=COLD)],
    )
    result = plan(src, [req], [previous(uuid4(), **pump())])
    assert result.targets[req[0]] in result.cards
    assert "article" not in req[2]["_identity"]


@pytest.mark.skipif(not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная PostgreSQL")
async def test_real_candidate_loading_reads_all_parameters(db):
    app, conn = db
    seller = await _add(conn, suppliers, name="Ремонт", slug=uuid4().hex)
    series = await _series(conn, seller)
    code = "CNP-" + uuid4().hex
    peers = []
    for n in (2, 4):
        pid = await _add(
            conn, products, name="Прежнее название", attributes={}, identity_key=uuid4().hex
        )
        oid = UUID(await _offer(conn, series, pid, 100, article=code))
        await conn.execute(
            update(offers)
            .where(offers.c.id == oid)
            .values(original_brand="CNP", original_name="Насос CNP " + code)
        )
        await conn.execute(
            update(observations)
            .where(observations.c.offer_id == oid)
            .values(original_payload={"param": [dict(name="Кол-во полюсов", value=str(n))]})
        )
        peers.append(pid)
    src = source()
    req = incoming(src, pump(code))
    result, old = await app.identity.plan(conn, [req], src)
    assert set(peers) <= old.keys()
    assert result.targets[req[0]] == peers[0]
    assert not (result.cards or result.redirects or result.moves)
