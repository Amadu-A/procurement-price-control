# tests/test_audit_run.py
"""Сквозное чтение серий, исходных строк и контроль отсутствия записи аудитором."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import text, update

from app.infrastructure.database.connection import database
from app.infrastructure.database.matching_audit import __main__ as program
from app.infrastructure.database.matching_audit import data
from app.infrastructure.database.matching_audit.data import reading, unchanged
from app.infrastructure.database.matching_audit.verify import verify
from app.infrastructure.database.schema import observations, products, suppliers
from tests.test_active_catalog import _add, _offer, _series
from tests.test_fiztech_postgres import db as db


def test_concurrent_publication_invalidates_audit():
    assert not unchanged({"revision": 1}, {"revision": 2})
    assert unchanged({"revision": 1, "snapshot": "1"}, {"revision": 1, "snapshot": "2"})


@pytest.mark.skipif(not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Выделенная БД")
async def test_live_audit(db, tmp_path, monkeypatch):
    c, _ = db
    engine = database(c.settings)
    try:
        async with reading(engine) as conn:
            assert await conn.scalar(text("SHOW transaction_read_only")) == "on"
    finally:
        await engine.dispose()
    # SQL чтения выполняем в той же внешней транзакции, что и синтетические записи.
    # Новая транзакция READ ONLY не увидит их до фиксации.
    for module in (program, data):
        monkeypatch.setattr(module, "reading", lambda engine: engine.begin())
    await c.terms.initialize()
    tag = uuid4().hex[:8]
    async with c.engine.begin() as conn:
        series = []
        for _ in range(2):
            seller = await _add(conn, suppliers, slug=uuid4().hex, name="Завод" + uuid4().hex)
            series.append(await _series(conn, seller))
        for idx in range(2):
            pid = await _add(conn, products, name="Клапан", identity_key=uuid4().hex, attributes={})
            for seller, dn in [(0, 15), (0, 25), (1, 25)] if not idx else [(1, 25)]:
                oid = await _offer(conn, series[seller], pid, 350, article="QL-" + tag)
                await conn.execute(
                    update(observations)
                    .where(observations.c.offer_id == oid)
                    .values(
                        original_payload={
                            "param": [dict(name="Условный проход", value=str(dn), unit="мм")]
                        }
                    )
                )
    stats = await program.run(c.engine, tmp_path, "test")
    checked = verify(tmp_path, "test")
    assert checked["signals"] >= 1
    assert verify(tmp_path, "test") == checked
    assert stats["active"]["extras"] >= 1
    assert stats["scopes"]["false_merges"]["groups"] >= 1
    assert stats["blocks"]["groups"] >= 1
    assert stats["risk"]["conflict_cards"] >= 1
    for name in (
        "REPORT.md",
        "summary.json",
        "same_supplier.csv",
        "false_merges.csv",
        "missed_merges.csv",
        "impact.csv",
        "components.csv",
        "groups.csv",
    ):
        assert (tmp_path / name).stat().st_size > 0
