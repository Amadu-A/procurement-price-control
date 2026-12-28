# tests/test_rotorica_review.py
"""Разделение пресса и шуруповёрта Rotorica с устаревшими полями XML в PostgreSQL."""

import os
from uuid import uuid4

import pytest
from lxml import etree
from sqlalchemy import func, select, text, update

from app.application.source_ports import SourcePriceList
from app.application.vi_openapi import ADAPTER, INN, KPP
from app.infrastructure.database import identity_review, rosma_run
from app.infrastructure.database.imports import Publisher
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.product_identity import ProductIdentityRepository, canonical_id
from app.infrastructure.database.rosma_rollback import save_plan
from app.infrastructure.database.schema import (
    jobs,
    observations,
    offers,
    price_lists,
    products,
    sources,
    suppliers,
    versions,
)
from app.infrastructure.sources.vseinstrumenti import catalog_parser
from tests.test_active_catalog import _add, _series
from tests.test_fiztech_postgres import db as db
from tests.test_rosma_matching_postgres import _make, _prices, _supplier

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная PostgreSQL"
)

_PRESS = "Пресс электрогидравлический Дн 12-110мм ProPresser M54E Rotorica RT.1412054"
_DRILL = (
    "Шуруповерт аккумуляторный ударный Rotorica Impact Drill 80B, 80 Нм, 20 В, "
    "2 аккумулятора 4 Ач (Makita), ЗУ, в кейсе BMC RT.91180204"
)
_PRESS_CODE = "RT.1412054"
_DRILL_CODE = "RT.91180204"
_OLD_MODEL = "propresser M54E"
_DRILL_MODEL = "Impact Drill 80B"
_SKU = "31146888"


def _xml(price):
    """Поставщик повторяет противоречивые поля и меняет только цену."""
    node = etree.fromstring(
        f'<offer id="123" available="true"><sku>{_SKU}</sku><name>{_DRILL}</name>'
        f"<vendor>Rotorica</vendor><vendorCode>{_PRESS_CODE}</vendorCode>"
        f"<model>{_OLD_MODEL}</model><price>{price}</price><currencyId>RUB</currencyId></offer>"
    )
    return catalog_parser.offer_row(node, _SKU, 1, [])


async def _pair(conn, ids):
    rows = await conn.execute(
        select(offers.c.id, offers.c.product_id, offers.c.supplier_article, offers.c.mpn_raw).where(
            offers.c.id.in_(ids)
        )
    )
    return {oid: (pid, article, mpn) for oid, pid, article, mpn in rows}


@pytest.fixture
async def rotorica_case(db, tmp_path, monkeypatch):
    c, conn = db
    await c.terms.initialize()
    await c.terms.pin()
    build = tmp_path / "BUILD_SHA"
    build.write_text("c" * 40)
    monkeypatch.setattr(rosma_run, "_BUILD", build)
    monkeypatch.setenv("PPC_RUN_SHA", "c" * 40)
    await conn.execute(text("SET LOCAL TIME ZONE 'UTC'"))
    dealer = await _supplier(conn)
    values = dict(brand="Rotorica", name=_PRESS, article=_PRESS_CODE)
    pid, press = await _make(conn, dealer, values, price=53000)
    await conn.execute(
        update(observations).where(observations.c.offer_id == press).values(original_payload=values)
    )
    key = await conn.scalar(select(offers.c.source_item_key).where(offers.c.id == press))
    await conn.execute(
        update(products)
        .where(products.c.id == pid)
        .values(attributes={"brand": "Rotorica", "identity_anchor": [str(dealer[1]), key]})
    )
    seller = await _add(conn, suppliers, name="ВИ", slug=uuid4().hex, inn=INN, kpp=KPP)
    vi = await _series(conn, seller)
    await conn.execute(
        update(sources).where(sources.c.id == vi[1]).values(kind="openapi", adapter=ADAPTER)
    )
    # Воспроизводим старый разбор независимо от того, как теперь работает парсер.
    old = dict(brand="Rotorica", name=_DRILL, article=_PRESS_CODE, model=_OLD_MODEL)
    _, drill = await _make(conn, vi, dict(old, sku=_SKU), product=pid, price=8700)
    raw = dict(_xml(8700)["raw"], _identity=old)
    await conn.execute(update(offers).where(offers.c.id == drill).values(source_item_key=_SKU))
    await conn.execute(
        update(versions)
        .where(versions.c.offer_id == drill)
        .values(
            source_type="price_list", listed_price=8700, price_with_vat=None, vat_mode="unknown"
        )
    )
    await conn.execute(
        update(observations)
        .where(observations.c.offer_id == drill)
        .values(source_item_key=_SKU, original_payload=raw, sheet_name=catalog_parser.MEMBER)
    )
    ids = [press, drill]
    initial = await _pair(conn, ids)
    assert initial == dict.fromkeys(ids, (pid, _PRESS_CODE, None))
    prices = await _prices(conn, ids)
    current = {row[0]: row[1] for row in prices}
    history = await identity_review._observations(conn, ids)
    members = list(map(str, ids))
    entry = dict(
        action="split",
        cards=[str(pid)],
        members=members,
        ids=members,
        versions=[str(current[oid]) for oid in ids],
        partition=[[member] for member in members],
        correct_xml=[members[1]],
        reason="В наименованиях пресса и шуруповёрта указаны разные полные коды производителя",
    )
    with pytest.raises(Conflict):
        await identity_review._calculate(conn, {"wrong": dict(entry, correct_xml=members)}, False)
    with pytest.raises(Conflict):
        await identity_review._calculate(conn, {"missing": dict(entry, correct_xml=[])}, False)
    save_plan(tmp_path / "approved.json", {"rotorica": entry})
    preview = await identity_review.review(conn, tmp_path)
    assert preview["moves"] == 1 and not preview["redirects"]
    assert await _pair(conn, ids) == initial
    result = await identity_review.review(conn, tmp_path, apply=True)
    assert result["moves"] == result["created"] == 1 and not result["repeat_moves"]
    assert not result["aliases"] and not result["refreshed"]
    assert await _prices(conn, ids) == prices
    assert await identity_review._observations(conn, ids) == history
    pair = await _pair(conn, ids)
    target = pair[drill][0]
    assert target != pid
    assert pair == {press: initial[press], drill: (target, _DRILL_CODE, None)}
    await _check_cards(conn, pid, target)
    return conn, ids, pair, vi, tmp_path / result["journal"], history


async def _check_cards(conn, pid, target):
    repo = ProductIdentityRepository(conn.engine, 100)
    plan, cards = await repo.plan(conn, product_ids={pid, target})
    assert not plan.moves and not plan.redirects and not plan.replaced
    assert cards[pid]["name"] == _PRESS
    assert cards[target]["name"] == _DRILL
    assert cards[target]["attributes"]["model"] == _DRILL_MODEL


async def test_rotorica_undo_restores_article_and_links(rotorica_case):
    """До новой публикации откат возвращает и прежнее поле, и прежнюю карточку."""
    conn, ids, pair, _, journal, history = rotorica_case
    pid, target = (pair[oid][0] for oid in ids)
    assert (await identity_review.undo(conn, journal))["restored"]
    assert await _pair(conn, ids) == dict.fromkeys(ids, (pid, _PRESS_CODE, None))
    assert await canonical_id(conn, target) == pid
    assert await identity_review._observations(conn, ids) == history


async def _publish(conn, series, row):
    """Публикует следующую редакцию одной серии через обычный план идентификации."""
    _, sid, previous = series
    source = (await conn.execute(select(sources).where(sources.c.id == sid))).mappings().one()
    await conn.execute(
        update(price_lists).where(price_lists.c.id == previous).values(is_current=False)
    )
    job = await _add(conn, jobs, source_id=sid, kind="upload", status="succeeded", actor="test")
    current = await _add(
        conn,
        price_lists,
        source_id=sid,
        job_id=job,
        sha256=uuid4().hex * 2,
        filename="catalog.zip" if source["kind"] == "openapi" else "third.xlsx",
        size=1,
        origin="manual",
        received_at=func.now(),
        is_current=True,
        parser_version="test",
        summary={},
    )
    parsed = SourcePriceList(None, [row], [], {}, [], "test")
    publisher = Publisher(100, ProductIdentityRepository(conn.engine, 100))
    counts = await publisher.publish(conn, dict(source), parsed, current, previous)
    return (series[0], sid, current), counts


async def test_rotorica_xml_return_and_third_dealer(rotorica_case):
    """Обновление, исчезновение и возврат не переносят цену на другой инструмент."""
    conn, ids, pair, vi, journal, _ = rotorica_case
    press, drill = ids
    pid, target = pair[press][0], pair[drill][0]
    current = select(offers.c.current_version_id).where(offers.c.id == drill)
    old_version = await conn.scalar(current)
    vi, changed = await _publish(conn, vi, _xml(8900))
    assert changed["new_versions"] == 1 and not changed["new_offers"]
    assert await _pair(conn, ids) == pair
    await _check_cards(conn, pid, target)
    with pytest.raises(Conflict):
        await identity_review.undo(conn, journal)

    other = etree.fromstring(
        "<offer><sku>10001234</sku><name>Пробная линейка</name>"
        "<price>100</price><currencyId>RUB</currencyId></offer>"
    )
    vi, missing = await _publish(conn, vi, catalog_parser.offer_row(other, "10001234", 1, []))
    available = select(offers.c.is_available_in_source).where(offers.c.id == drill)
    assert missing["disabled_items"] == 1 and await conn.scalar(available) is False
    assert await _pair(conn, ids) == pair
    _, returned = await _publish(conn, vi, _xml(9100))
    assert not returned["new_offers"] and await conn.scalar(available) is True
    assert await _pair(conn, ids) == pair
    await _check_cards(conn, pid, target)

    third = await _supplier(conn)
    values = dict(brand="Rotorica", name=_DRILL, article=_DRILL_CODE, model=_DRILL_MODEL)
    row = dict(
        source_key="dealer-1",
        primary=True,
        sheet="Прайс",
        row=1,
        raw=values,
        values=dict(
            values, listed_price="9000", currency="RUB", price_flags={"listed_price": "numeric"}
        ),
    )
    await _publish(conn, third, row)
    dealer_card = select(offers.c.product_id).where(offers.c.source_id == third[1])
    assert (await conn.execute(dealer_card)).scalar_one() == target
    assert await _pair(conn, ids) == pair
    await _check_cards(conn, pid, target)

    rows = (
        await conn.execute(
            select(versions.c.id, versions.c.listed_price, observations.c.original_payload)
            .join_from(observations, versions, observations.c.offer_version_id == versions.c.id)
            .where(observations.c.offer_id == drill)
            .order_by(observations.c.id)
        )
    ).all()
    assert rows[0].id == old_version
    assert [r.listed_price for r in rows] == [8700, 8900, 9100]
    assert await conn.scalar(current) == rows[-1].id
    for _, _, raw in rows:
        assert raw["vendorCode"] == _PRESS_CODE and raw["model"] == _OLD_MODEL
        assert raw["name"] == _DRILL and raw["sku"] == _SKU
