# tests/test_ld_valve_review.py
"""Адресное разделение газового крана и двух публикаций крана для воды в PostgreSQL."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import select, text, update

from app.application.vi_openapi import ADAPTER, INN, KPP
from app.infrastructure.database import identity_review, rosma_run
from app.infrastructure.database.active_offers import active_offer, offer_tables
from app.infrastructure.database.jobs import Conflict, log
from app.infrastructure.database.product_identity import ProductIdentityRepository, canonical_id
from app.infrastructure.database.rosma_rollback import save_plan
from app.infrastructure.database.schema import observations, offers, products, sources, suppliers
from tests.test_active_catalog import _add, _series
from tests.test_fiztech_postgres import db as db
from tests.test_rosma_matching_postgres import _make, _prices, _supplier

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная PostgreSQL"
)

_ARTICLE = "47.40.В-Н.Р"
_GAS = (
    "Кран шаровой латунь никелированная газ Pride Ду 40 Ру25 ВР/НР рычаг "
    "аналог 11б27п1 LD 47.40.В-Н.Р"
)
_WATER = (
    "Кран шаровой латунный LD PRIDE Pride 47.40.В-Н.Р Ду 40 Ру 25 рычаг с биркой LD 47.122.2.40.M02"
)


async def _publications(conn, pid):
    """Воспроизводит зарегистрированный переход ВИ от XLSX к OpenAPI."""
    seller = await _add(conn, suppliers, name="ВИ", slug=uuid4().hex, inn=INN, kpp=KPP)
    old = await _series(conn, seller, "vi-xlsx")
    current = await _series(conn, seller)
    await conn.execute(
        update(sources).where(sources.c.id == current[1]).values(kind="openapi", adapter=ADAPTER)
    )
    await log(
        conn,
        "source_update",
        "test",
        "succeeded",
        supplier_id=seller,
        source_id=current[1],
        details={"previous_xlsx_source": str(old[1])},
    )
    ids = []
    for series, price in ((current, 4100), (old, 3900)):
        values = dict(brand="LD", name=_WATER, sku="00987123")
        _, oid = await _make(conn, series, values, product=pid, price=price)
        raw = dict(values)
        if series == current:
            raw["param"] = [
                {"name": "Газовый", "value": "нет"},
                {"name": "Область применения", "value": "вода"},
            ]
        await conn.execute(
            update(offers).where(offers.c.id == oid).values(source_item_key=values["sku"])
        )
        await conn.execute(
            update(observations)
            .where(observations.c.offer_id == oid)
            .values(source_item_key=values["sku"], original_payload=raw)
        )
        ids.append(oid)
    return ids


@pytest.fixture
async def valve_case(db, tmp_path, monkeypatch):
    c, conn = db
    await c.terms.initialize()
    await c.terms.pin()
    build = tmp_path / "BUILD_SHA"
    build.write_text("c" * 40)
    monkeypatch.setattr(rosma_run, "_BUILD", build)
    monkeypatch.setenv("PPC_RUN_SHA", "c" * 40)
    await conn.execute(text("SET LOCAL TIME ZONE 'UTC'"))
    dealer = await _supplier(conn)
    values = dict(brand="LD", name=_GAS, article=_ARTICLE)
    pid, gas = await _make(conn, dealer, values, price=4300)
    await conn.execute(
        update(observations).where(observations.c.offer_id == gas).values(original_payload=values)
    )
    key = await conn.scalar(select(offers.c.source_item_key).where(offers.c.id == gas))
    await conn.execute(
        update(products)
        .where(products.c.id == pid)
        .values(attributes={"brand": "LD", "identity_anchor": [str(dealer[1]), key]})
    )
    xml, xlsx = await _publications(conn, pid)
    ids = [gas, xml, xlsx]
    versions = {row[0]: row[1] for row in await _prices(conn, ids)}
    members = list(map(str, ids))
    entry = dict(
        action="split",
        cards=[str(pid)],
        members=members,
        ids=members,
        versions=[str(versions[oid]) for oid in ids],
        partition=[members[:1], members[1:]],
        reason="Газовое исполнение и кран для воды с полным обозначением LD",
    )
    return conn, pid, ids, entry


async def test_review_requires_legacy_neighbor(valve_case, tmp_path):
    """Невидимую в каталоге публикацию нельзя потерять при разделении."""
    conn, _, ids, entry = valve_case
    entry["partition"][1].pop()
    save_plan(tmp_path / "approved.json", {"ld": entry})
    with pytest.raises(Conflict, match="состав"):
        await identity_review.review(conn, tmp_path)
    assert not (tmp_path / "review.json").exists()
    assert len(await _prices(conn, ids)) == 3


async def test_split_replan_and_restore_ld_valves(valve_case, tmp_path):
    """Проверяет обычный план без ручных подсказок и возврат всей истории."""
    conn, pid, ids, entry = valve_case
    gas, xml, xlsx = ids
    prices = await _prices(conn, ids)
    history = await identity_review._observations(conn, ids)

    async def links(*, live=False):
        stmt = select(offers.c.id, offers.c.product_id).where(offers.c.id.in_(ids))
        if live:
            stmt = stmt.select_from(offer_tables()).where(active_offer())
        return dict((await conn.execute(stmt)).all())

    save_plan(tmp_path / "approved.json", {"ld": entry})
    preview = await identity_review.review(conn, tmp_path)
    assert preview["moves"] == 2 and not preview["redirects"]
    assert await links() == dict.fromkeys(ids, pid)
    assert await links(live=True) == {gas: pid, xml: pid}

    result = await identity_review.review(conn, tmp_path, apply=True)
    assert result["moves"] == 2 and result["created"] == 1 and not result["repeat_moves"]
    water = (await links())[xml]
    assert water != pid
    assert await links() == {gas: pid, xml: water, xlsx: water}
    assert await links(live=True) == {gas: pid, xml: water}
    assert await _prices(conn, ids) == prices
    assert await identity_review._observations(conn, ids) == history

    repo = ProductIdentityRepository(conn.engine, 100)
    plan, cards = await repo.plan(conn, product_ids={pid, water})
    assert cards[pid]["name"] == _GAS
    assert cards[water]["name"] == _WATER.replace("LD PRIDE Pride", "LD Pride") + " · для жидкости"
    assert not plan.moves and not plan.redirects and not plan.replaced
    # Третий продавец не указал ни среду, ни полное заводское обозначение.
    third, _ = await _make(
        conn, await _supplier(conn), dict(brand="LD", article=_ARTICLE, name="Кран Pride Ду 40")
    )
    again, _ = await repo.plan(conn, product_ids={pid, water, third})
    assert not again.moves and not again.redirects and not again.replaced

    assert (await identity_review.undo(conn, tmp_path / result["journal"]))["restored"]
    assert await links() == dict.fromkeys(ids, pid)
    assert await links(live=True) == {gas: pid, xml: pid}
    assert await canonical_id(conn, water) == pid
    assert await _prices(conn, ids) == prices
    assert await identity_review._observations(conn, ids) == history
