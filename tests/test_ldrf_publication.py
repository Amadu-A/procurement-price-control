# tests/test_ldrf_publication.py
"""Полный цикл приёмки сохранённого экспорта ЛД на изолированной PostgreSQL."""

import json
import os
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.application.source_ports import LdrfReview
from app.domain.source_schedule import MOSCOW_TIMEZONE
from app.infrastructure.database.active_offers import active_offer, offer_tables
from app.infrastructure.database.ldrf_registration import register, replay, snapshot_path
from app.infrastructure.database.schema import observations, offers, price_lists, sources, versions
from app.infrastructure.sources import ldrf_http
from tests.test_fiztech_postgres import db as db
from tests.test_ldrf_identity import CODE, PARAMS, TITLE
from tests.test_ldrf_identity_postgres import EAST, WEST, product

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"),
    reason="Нужна отдельная PostgreSQL procurement_quality с применёнными миграциями",
)


def _row(stocks):
    row = product(100, CODE, TITLE, stocks, PARAMS.copy())
    row["price"] = "196378.00"
    row["prices"] = [
        dict(priceType=code, priceTypeName=name, priceTypeNameShort=name, price=amount)
        for code, name, amount in (
            ("moc", "МОЦ", "137464.60"),
            ("retail", "РРЦ", row["price"]),
            ("personal", "Персональная", "108007.90"),
        )
    ]
    return row


def _save(c, row):
    body = json.dumps({"products": [row]}, ensure_ascii=False).encode("utf-8")
    checksum = sha256(body).hexdigest()
    path = snapshot_path(c.storage, checksum)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return dict(
        sha256=checksum, size=len(body), http=200, seconds=3.5, end=datetime.now(UTC).isoformat()
    )


async def _queue(c, conn, sid, row):
    descriptor = _save(c, row)
    jid = uuid4()
    await c.jobs.queue_job(conn, jid, sid, "operator", ldrf_snapshot=descriptor)
    return jid, descriptor


async def _run(c, jid):
    job, source = await c.jobs.claim(jid)
    try:
        await c.import_price.execute(job, source, c.jobs.progress)
    except Exception as error:
        await c.import_store.finish(job, error=str(error))
        raise
    result = await c.jobs.get(jid)
    assert result["status"] == "succeeded"
    assert not await c.jobs.claim(jid)
    return result["progress"]


async def _current(conn, sid):
    return (
        await conn.execute(
            select(
                price_lists.c.id.label("price_id"),
                price_lists.c.path,
                offers.c.id.label("offer_id"),
                offers.c.product_id,
                offers.c.current_version_id,
                active_offer().label("visible"),
                versions.c.listed_price,
                versions.c.price_unit,
                versions.c.vat_mode,
                versions.c.source_terms,
            )
            .select_from(
                offer_tables()
                .join(versions, versions.c.id == offers.c.current_version_id)
                .join(price_lists, price_lists.c.source_id == offers.c.source_id)
            )
            .where(offers.c.source_id == sid, price_lists.c.is_current)
        )
    ).one()


async def _counts(conn, sid):
    return (
        await conn.execute(
            select(
                select(func.count()).where(price_lists.c.source_id == sid).scalar_subquery(),
                select(func.count()).where(observations.c.source_id == sid).scalar_subquery(),
                select(func.count())
                .select_from(versions.join(offers, versions.c.offer_id == offers.c.id))
                .where(offers.c.source_id == sid)
                .scalar_subquery(),
            )
        )
    ).one()


def _stocks(current):
    return {
        int(item["warehouseId"]): Decimal(str(item["availableQuantity"]))
        for item in current.source_terms["warehouseStocks"]
    }


@pytest.fixture
async def published(db, monkeypatch):
    c, conn = db

    def forbidden(*args, **kwargs):
        pytest.fail("Повторная выгрузка при разборе сохранённого снимка")

    monkeypatch.setattr(ldrf_http, "fetch", forbidden)
    c.catalog_enrichment.models = None
    first = _save(c, _row([WEST, EAST]))
    setup = await register(c.jobs, MOSCOW_TIMEZONE, initial=first)
    sid = setup["source_id"]
    await _run(c, setup["job_id"])
    current = await _current(conn, sid)
    assert current.visible and _stocks(current) == {1: 12, 2: 15}
    assert current.listed_price == Decimal("108007.90")
    assert current.source_terms["selected"] == "personal"
    assert current.price_unit is None and current.vat_mode == "unknown"
    assert sha256(c.storage.path(current.path).read_bytes()).hexdigest() == first["sha256"]
    assert not snapshot_path(c.storage, first["sha256"]).exists()
    assert await _counts(conn, sid) == (1, 1, 1)
    return c, conn, sid, current


async def test_duplicates_order_and_stock_only_update(published):
    c, conn, sid, first = published
    reordered = _row([EAST, WEST])
    reordered["prices"].reverse()
    reordered["properties"].reverse()
    for row in (_row([WEST, EAST]), reordered):
        jid, snapshot = await _queue(c, conn, sid, row)
        await _run(c, jid)
        assert await _current(conn, sid) == first
        assert await _counts(conn, sid) == (1, 1, 1)
        checked = await conn.scalar(select(sources.c.last_checked_at).where(sources.c.id == sid))
        assert checked == datetime.fromisoformat(snapshot["end"])
    jid, _ = await _queue(c, conn, sid, _row([dict(EAST, availableQuantity=17)]))
    await _run(c, jid)
    changed = await _current(conn, sid)
    assert changed.offer_id == first.offer_id and changed.product_id == first.product_id
    assert changed.current_version_id != first.current_version_id
    assert changed.listed_price == first.listed_price and changed.visible
    assert _stocks(changed) == {2: 17}
    assert await _counts(conn, sid) == (2, 2, 2)


async def test_specification_stock_metadata_is_not_a_sheet(published):
    c, _, _, first = published
    pid = str(first.product_id)
    cards = await c.spec_catalog.cards([pid], structured=True)
    [fact] = cards[pid]["offer_facts"]
    assert fact["id"] == str(first.offer_id)
    assert "sheet_profile" not in fact and "row_name" not in fact
    groups, _ = await c.spec_catalog.commercial([pid])
    assert groups[pid][0]["source_terms"]["selected"] == "personal"


async def test_loss_review_approval_return_and_rollback(published):
    c, conn, sid, first = published
    jid, lost = await _queue(c, conn, sid, _row([]))
    with pytest.raises(LdrfReview):
        await _run(c, jid)
    failed = await c.jobs.get(jid)
    assert failed["status"] == "failed" and failed["progress"]["ldrf_review"]
    assert snapshot_path(c.storage, lost["sha256"]).is_file()
    assert await _current(conn, sid) == first
    assert await _counts(conn, sid) == (1, 1, 1)
    await _run(c, await replay(c, "accept", jid))
    hidden = await _current(conn, sid)
    assert not hidden.visible and _stocks(hidden) == {}
    assert not await c.spec_catalog.cards([str(first.product_id)], structured=True)
    assert not (await c.spec_catalog.commercial([str(first.product_id)]))[0]
    assert await _counts(conn, sid) == (2, 2, 2)
    jid, _ = await _queue(c, conn, sid, _row([dict(WEST, availableQuantity=19)]))
    await _run(c, jid)
    restored = await _current(conn, sid)
    assert restored.visible and _stocks(restored) == {1: 19}
    await c.import_store.rotate(sid)
    await _run(c, await replay(c, "rollback", hidden.price_id))
    rolled_back = await _current(conn, sid)
    assert not rolled_back.visible and _stocks(rolled_back) == {}
    assert c.storage.path(hidden.path).is_file()
    assert c.storage.path(restored.path).is_file()
    for current in (hidden, restored, rolled_back):
        assert current.offer_id == first.offer_id and current.product_id == first.product_id


async def test_failure_after_writing_rows_does_not_switch_price_list(published, monkeypatch):
    c, conn, sid, first = published
    publisher = c.import_store.publisher
    publish = publisher.publish

    async def interrupt(*args, **kwargs):
        await publish(*args, **kwargs)
        assert await _counts(conn, sid) == (2, 2, 2)
        raise RuntimeError("Остановка до переключения прайса")

    monkeypatch.setattr(publisher, "publish", interrupt)
    jid, _ = await _queue(c, conn, sid, _row([WEST, dict(EAST, availableQuantity=16)]))
    with pytest.raises(RuntimeError, match="до переключения"):
        await _run(c, jid)
    assert (await c.jobs.get(jid))["status"] == "failed"
    assert await _current(conn, sid) == first
    assert await _counts(conn, sid) == (1, 1, 1)
