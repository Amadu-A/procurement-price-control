# tests/test_identity_review.py
"""Адресная правка двух групп, отказ при изменении версии и восстановление PostgreSQL."""

import os

import pytest
from sqlalchemy import select, text, update

from app.infrastructure.database import identity_review as review
from app.infrastructure.database import rosma_run
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.rosma_rollback import save_plan
from app.infrastructure.database.schema import offers
from tests.test_fiztech_postgres import db as db
from tests.test_rosma_matching_postgres import _make, _prices, _supplier


@pytest.mark.skipif(not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Изолированная БД")
async def test_two_reviewed_groups_and_recovery(db, tmp_path, monkeypatch):
    _, conn = db
    build = tmp_path / "BUILD_SHA"
    build.write_text("a" * 40)
    monkeypatch.setattr(rosma_run, "_BUILD", build)
    monkeypatch.setenv("PPC_RUN_SHA", "a" * 40)
    first, second = await _supplier(conn), await _supplier(conn)
    spec = dict(article="C-2233", brand="Fixture", name="Клапан PN20 DN50")
    p1, x = await _make(conn, first, spec)
    p2, y = await _make(conn, second, spec)
    other = dict(spec, article="C-8888")
    p3, z = await _make(conn, first, other)
    _, w = await _make(conn, second, dict(other, name="Клапан PN40 DN50"), product=p3)
    ids = [x, y, z, w]
    await conn.execute(
        text("UPDATE processing_jobs SET status='succeeded' WHERE status IN ('queued','running')")
    )
    prices = await _prices(conn, ids)

    async def links():
        return dict(
            (
                await conn.execute(
                    select(offers.c.id, offers.c.product_id).where(offers.c.id.in_(ids))
                )
            ).all()
        )

    before = await links()

    def entry(op, keys, cards):
        members = list(map(str, keys))
        return dict(
            action=op,
            reason="Проверены обозначения и номиналы",
            members=members,
            ids=members,
            cards=list(map(str, cards)),
            versions=[str(next(r[1] for r in prices if r[0] == k)) for k in keys],
        )

    save_plan(
        tmp_path / "approved.json",
        dict(a=entry("merge", [x, y], [p1, p2]), b=entry("split", [z, w], [p3])),
    )
    assert (await review.review(conn, tmp_path))["moves"] == 2
    assert await links() == before
    async with conn.begin_nested() as sp:
        await conn.execute(
            update(offers).where(offers.c.id == x).values(original_name="Клапан PN16 DN50")
        )
        with pytest.raises(Conflict):
            await review.review(conn, tmp_path, apply=True)
        await sp.rollback()
    result = await review.review(conn, tmp_path, apply=True)
    after = await links()
    assert after[x] == after[y] and after[z] != after[w] and p3 in (after[z], after[w])
    assert await _prices(conn, ids) == prices
    assert result["repeat_moves"] == 0
    with pytest.raises(Conflict):
        await review.review(conn, tmp_path, apply=True)
    for _ in range(2):
        assert (await review.undo(conn, tmp_path / result["journal"]))["restored"]
    assert await links() == before
    assert await _prices(conn, ids) == prices


@pytest.mark.skipif(not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Изолированная БД")
async def test_code_in_name_only_returns_candidates_in_both_paths(db):
    from app.infrastructure.database.product_identity import candidate_products, recovery_candidates

    _, conn = db
    a, b = await _supplier(conn), await _supplier(conn)
    pid, _ = await _make(conn, a, dict(brand="Фирма", article="XYZ-00215", name="Корпус"))
    incoming = [((b[1], "k"), dict(brand="Фирма", name="Корпус XYZ-00215", article=None), {})]
    src = dict(id=b[1], supplier_id=b[0], config={"parser": "other"})
    for method in (candidate_products, recovery_candidates):
        assert pid in await method(conn, src, incoming)
