# tests/test_identity_review.py
"""Адресная правка двух групп, отказ при изменении версии и восстановление PostgreSQL."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text, update

from app.infrastructure.database import identity_review as review
from app.infrastructure.database import rosma_run
from app.infrastructure.database.jobs import Conflict, log
from app.infrastructure.database.product_identity import Item, canonical_id, make_plan
from app.infrastructure.database.rosma_rollback import save_plan
from app.infrastructure.database.schema import offers, products
from tests.test_active_catalog import _add
from tests.test_fiztech_postgres import db as db
from tests.test_rosma_matching_postgres import _make, _prices, _supplier


@pytest.mark.skipif(not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Изолированная БД")
async def test_two_reviewed_groups_and_recovery(db, tmp_path, monkeypatch):
    c, conn = db
    await c.terms.initialize()
    await c.terms.pin()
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


async def _archive(conn, pid, pn):
    return await _add(
        conn,
        products,
        name=f"Клапан PN{pn} DN50",
        identity_key=uuid4().hex,
        attributes={"merged_into": str(pid)},
        archived_at=func.now(),
    )


@pytest.mark.skipif(not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Изолированная БД")
@pytest.mark.parametrize("pressures", [(16, 16, 25), (16, 25, 40), (16, 25, 25)])
async def test_exact_membership_and_reversal(db, tmp_path, monkeypatch, pressures):
    """Два или три исполнения, в том числе два кода одного поставщика."""
    c, conn = db
    await c.terms.initialize()
    await c.terms.pin()
    build = tmp_path / "BUILD_SHA"
    build.write_text("b" * 40)
    monkeypatch.setattr(rosma_run, "_BUILD", build)
    monkeypatch.setenv("PPC_RUN_SHA", "b" * 40)
    first, second = await _supplier(conn), await _supplier(conn)
    pid = None
    ids = []
    for series, pn in zip((first, second, first), pressures, strict=True):
        spec = dict(article="U-0912", brand="Fixture", name=f"Клапан PN{pn} DN50")
        pid, oid = await _make(conn, series, spec, product=pid)
        ids.append(oid)
    key = await conn.scalar(select(offers.c.source_item_key).where(offers.c.id == ids[0]))
    await conn.execute(
        update(products)
        .where(products.c.id == pid)
        .values(attributes={"identity_anchor": [str(first[1]), key]})
    )
    await conn.execute(
        text("UPDATE processing_jobs SET status='succeeded' WHERE status IN ('queued','running')")
    )
    prices = await _prices(conn, ids)
    members = list(map(str, ids))
    parts = [
        [k for k, p in zip(members, pressures, strict=True) if p == pn]
        for pn in sorted(set(pressures))
    ]
    entry = dict(
        cards=[str(pid)],
        action="split",
        reason="Различное давление PN при одном Ду",
        ids=members,
        members=members,
        partition=parts,
        versions=[str(next(r[1] for r in prices if r[0] == k)) for k in ids],
    )
    bad = tmp_path / "other"
    save_plan(bad / "approved.json", dict(a=dict(entry, partition=parts[::-1])))
    with pytest.raises(Conflict):
        await review.review(conn, bad)
    old = await _archive(conn, pid, pressures[0])
    alias = await _archive(conn, pid, pressures[-1])
    entry["aliases"] = {str(alias): members[-1]}
    save_plan(tmp_path / "approved.json", dict(a=entry))
    with pytest.raises(Conflict, match="архивный адрес"):
        await review.review(conn, tmp_path)
    await log(
        conn, "product_merge", "test", "succeeded", details={"redirects": {str(alias): str(pid)}}
    )
    saved = update(products).where(products.c.id == alias)
    for fields in (
        dict(mpn="U-0912-A"),
        dict(attributes={"merged_into": str(pid), "identity_anchor": [str(first[1]), key]}),
    ):
        async with conn.begin_nested() as sp:
            await conn.execute(saved.values(**fields))
            with pytest.raises(Conflict, match="архивный адрес"):
                await review.review(conn, tmp_path)
            await sp.rollback()
    if pressures[-1] == pressures[1]:
        # При двух одинаковых именах и времени записи нужна точная ссылка на строку источника.
        with pytest.raises(Conflict, match="архивный адрес"):
            await review.review(conn, tmp_path)
        key = await conn.scalar(select(offers.c.source_item_key).where(offers.c.id == ids[-1]))
        await conn.execute(
            saved.values(
                attributes={"merged_into": str(pid), "identity_anchor": [str(first[1]), key]}
            )
        )
    assert (await review.review(conn, tmp_path))["aliases"] == entry["aliases"]
    result = await review.review(conn, tmp_path, apply=True)
    links = dict(
        (
            await conn.execute(select(offers.c.id, offers.c.product_id).where(offers.c.id.in_(ids)))
        ).all()
    )
    assert links[ids[0]] == pid
    assert len(set(links.values())) == len(parts)
    assert (links[ids[1]] == pid) == (pressures[0] == pressures[1])
    assert result["created"] == len(parts) - 1
    assert await canonical_id(conn, alias) == links[ids[-1]]
    assert await canonical_id(conn, old) == pid
    assert await _prices(conn, ids) == prices
    assert (await review.undo(conn, tmp_path / result["journal"]))["restored"]
    assert await canonical_id(conn, alias) == await canonical_id(conn, old) == pid
    assert set(
        (await conn.scalars(select(offers.c.product_id).where(offers.c.id.in_(ids)))).all()
    ) == {pid}


def test_independent_splits_cannot_share_a_new_product():
    """Два разрешённых разделения не означают разрешение объединить выделенные части."""
    catalog, entries, records, selected = {}, {}, {}, {}
    for initial in (16, 40):
        pid = uuid4()
        members = []
        for pn in (initial, 25):
            source, oid = uuid4(), uuid4()
            members.append(str(oid))
            values = dict(name=f"Клапан PN{pn} DN50", article="U-0912", brand="Fixture")
            entries[source, str(pn)] = Item(pid, oid, uuid4(), values)
            records[oid] = dict(
                product_id=pid,
                original_name=values["name"],
                original_brand=values["brand"],
                supplier_article=values["article"],
                mpn_raw=None,
                original_manufacturer=None,
                facts={},
            )
            if pn == initial:
                catalog[pid] = dict(
                    created_at=1, attributes={"identity_anchor": [str(source), str(pn)]}
                )
        selected[str(pid)] = dict(
            action="split",
            cards=[str(pid)],
            reason="Различное давление PN",
            members=members,
            ids=members,
            partition=[[i] for i in members],
        )
    plan = make_plan(catalog, entries, [], {}, {}, {}, set(), set(), [])
    assert len(plan.moves) == 2 and len(set(plan.moves.values())) == 1
    with pytest.raises(Conflict, match="независимых групп"):
        review._validate(selected, records, plan, review._scope(selected))


@pytest.mark.parametrize("guard", ["onec", "discount", "document"])
def test_review_does_not_override_protected_product(guard):
    pid, a, b = uuid4(), uuid4(), uuid4()
    entries = {
        (source, str(pn)): Item(pid, uuid4(), source, dict(name=f"Клапан PN{pn}", article="U-8110"))
        for source, pn in ((a, 16), (b, 25))
    }
    plan = make_plan(
        {pid: dict(attributes={})},
        entries,
        [],
        {},
        {pid: {uuid4()}} if guard == "onec" else {},
        {pid: {(a, uuid4())}} if guard == "discount" else {},
        {pid} if guard == "document" else set(),
        set(),
        [],
    )
    assert plan.reasons["linked_split"] == 1
    assert not plan.moves and not plan.cards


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
