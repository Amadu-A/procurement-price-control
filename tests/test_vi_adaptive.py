# tests/test_vi_adaptive.py
"""Регрессии по границам, пересечениям, переключению режима и сохранности публикаций."""

import json
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from test_postgres import consume, ok
from test_postgres import flow as flow
from test_vi_openapi import archive
from test_vi_products import drain_test_index, postgres
from test_vi_roots import document, product
from test_vi_weekly import prepare

from app.application.source_ports import SourceAccessError
from app.application.vi_branches import choose, page_end, topology
from app.application.vi_openapi import MOSCOW
from app.application.vi_probes import probe_summary
from app.application.vi_products import RejectedSearch
from app.infrastructure.database.vi_adaptive_report import folder
from app.infrastructure.sources.vseinstrumenti.sections import section_rows


@pytest.mark.parametrize("size", [0, 39, 40, 41, 636, 10000, 10041, 20137])
def test_raw_cursor(size):
    pos = 0
    while True:
        n = min(40, size - pos)
        end = page_end(pos, n, 40, False, 10000)
        pos += n
        if end:
            break
    assert pos == size
    assert end == ("visible_edge" if size == 10000 else "checked" if size else "empty")


def test_branch_proof_and_own_positions():
    tree = topology(
        section_rows(
            {"a": (None, "Tools"), "b": ("a", "Parts"), "c": ("a", "Parts"), "d": ("b", "Bolts")}
        ),
        {"a": 1, "d": 5},
        None,
    )
    assert tree[0]["subtree"] == 6
    direct = {"a": dict(missing=1), "d": dict(seen=5), "c": dict(lost=1)}
    state, plan = choose(
        tree,
        direct,
        [("Tools", "d", 5)],
        {("Tools", "asc"): "visible_edge"},
        dict(edge=5, desc=True),
        {},
    )
    assert state["b"]["state"] == "covered" and state["c"]["state"] == "pending"
    assert set(plan) == {("Parts", "asc"), ("Tools", "desc")}
    state, plan = choose(
        tree,
        {"a": dict(seen=1), "d": dict(seen=5), "c": dict(seen=2)},
        [("Tools", "d", 5), ("Tools", "c", 2), ("Tools", "a", 1)],
        {("Tools", "asc"): "checked"},
        {},
        {},
    )
    assert not plan and state["a"]["state"] == "verified"


def test_matrix_gap_tie_same_and_partial():
    def row(pos, sku, side="asc"):
        return dict(
            term="A",
            direction=side,
            position=pos,
            http=200,
            observed="now",
            size=2,
            ms=10,
            products=[dict(sku=n, prices=dict(price=1)) for n in sku],
            request=1,
        )

    data = [row(0, [1, 2]), row(2, []), row(4, [3]), row(6, [2, 1])]
    for last, expected in (([1, 2], 0), ([2, 4], 1)):
        table, results = probe_summary([*data, row(0, last, "desc")], {})
        assert results["A"]["gain"] == expected
        assert results["A"]["gaps"]["asc"] == 2
        assert "repeat_of" in table
    assert page_end(10000, 0, 40, False, None, 10000) == "gap"
    assert page_end(10000, 40, 40, True) == "repeated"
    nodes = topology(section_rows({"a": (None, "A")}), {"a": 20001}, None)
    state, plan = choose(
        nodes,
        {"a": {"missing": 1, "seen": 20000}},
        [],
        {("A", "asc"): "visible_edge", ("A", "desc"): "visible_edge"},
        {"desc": True},
        {},
    )
    assert not plan and state["a"]["state"] == "partial"


async def matrix(c, sid, base):
    cid = uuid4()
    d = folder(c.storage, cid)
    rows = []
    async with c.engine.begin() as conn:
        snap, rev = (
            await conn.execute(
                text("SELECT snapshot,revision FROM vi_cycles WHERE id=:base"), dict(base=base)
            )
        ).one()
        for side in ("asc", "desc"):
            for offset in (0, 2, 4, 6):
                req = await conn.scalar(
                    text("""INSERT INTO vi_requests(method,cycle_id,term,position,status) VALUES
                   ('products',:cid,'Tools',:pos,200) RETURNING id"""),
                    dict(cid=cid, pos=offset),
                )
                data = (
                    []
                    if offset
                    else [product(n) for n in ([12301, 12302] if side == "asc" else [12303, 12304])]
                )
                rows.append(
                    dict(
                        region=MOSCOW,
                        size=2,
                        order_by="price",
                        source=str(sid),
                        snapshot=str(snap),
                        revision=rev,
                        direction=side,
                        term="Tools",
                        position=offset,
                        request=req,
                        http=200,
                        ms=150,
                        observed=datetime.now(UTC).isoformat(),
                        products=data,
                    )
                )
    (d / "controls.csv").write_text(
        "sku,id,product_id,wholesale_price,retail_price,available_quantity,listed_price\n999000,"
        + str(uuid4())
        + ","
        + str(uuid4())
        + ",5.50,5.50,,7.50\n"
    )
    (d / "complete").write_text(str(len(rows)))
    (d / "matrix.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return cid


@postgres
@pytest.mark.parametrize("cancel", [False, True])
async def test_two_directions_cache_and_standby(flow, monkeypatch, cancel):  # noqa: F811
    client, c = flow
    sid = await prepare(client, c, document())
    sync = c.vi_sync
    c.settings.vi_products_page_size = 2
    base = (await sync.command(sid, "start"))["cycle"]
    await sync.step()
    await sync.command(sid, "pause", cycle_id=base)
    cid = await matrix(c, sid, base)
    await sync.command(sid, "adaptive", cycle_id=base, matrix=cid)
    assert (await sync.command(sid, "status", cycle_id=base))["status"] == "standby"
    calls = []

    def search(src, term, limit, pos, sort):
        assert term != "Tools"
        calls.append((term, sort, pos))
        return {"products": [product(12301)] if term == "Parts" else []}

    monkeypatch.setattr(c.vi, "search", search)
    await sync.step()
    await sync.command(sid, "pause", cycle_id=cid)
    if cancel:
        back = await sync.command(sid, "return-leaves", cycle_id=cid)
        assert back["cycle"] == base and back["status"] == "paused"
        await sync.command(sid, "cancel")
        return
    await sync.command(sid, "resume", cycle_id=cid)
    for _ in range(24):
        await drain_test_index(c)
        await sync.step(pipeline=True)
        status = await sync.command(sid, "status", cycle_id=cid)
        if status["status"] != "running":
            break
    assert status["status"] == "partial", status["error"]
    assert status["stats"]["decision"] == "leaves"
    assert (
        status["stats"]["checks"]["broken_links"] == 1
        and not status["stats"]["checks"]["quantities"]
    )
    assert ("Parts", "asc", 0) in calls and len(set(calls)) == len(calls)
    async with c.engine.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT count(*) FROM vi_pages WHERE cycle_id=:cid AND term='Tools'"),
                dict(cid=cid),
            )
            == 4
        )
        assert (
            await conn.scalar(
                text("SELECT count(*) FROM vi_results WHERE cycle_id=:cid"), dict(cid=cid)
            )
            == 4
        )
    assert (folder(c.storage, cid) / "RESULT.md").exists()
    assert (await sync.command(sid, "rollback", cycle_id=cid, skus=["12302"]))["withdrawn"] == 1


@postgres
@pytest.mark.parametrize("fresh", [False, True])
async def test_xml_supersedes_adaptive(flow, monkeypatch, fresh):  # noqa: F811
    client, c = flow
    sid = await prepare(client, c, document(), etag='"test"')
    c.import_store.vi_sync_enabled = True
    sync = c.vi_sync
    leaf = (await sync.command(sid, "start"))["cycle"]
    await sync.step()
    await sync.command(sid, "pause", cycle_id=leaf)
    cid = (await sync.command(sid, "adaptive", cycle_id=leaf))["cycle"]

    def serve(request):
        if not fresh:
            assert request.headers["If-None-Match"] == '"test"'
            return httpx.Response(304)
        return httpx.Response(200, content=archive(document().replace(b"11:15:00", b"11:16:00")))

    monkeypatch.setattr(c.vi, "transport", lambda: httpx.MockTransport(serve))
    reply = ok(await client.post(f"/api/v1/sources/{sid}/refresh"), 202)
    assert not await sync.claim()
    job = await consume(c, reply["id"])
    assert job["status"] == "succeeded", job.get("error")
    for item in (leaf, cid):
        assert (await sync.command(sid, "status", cycle_id=item))["status"] == "superseded"
    assert (await sync.command(sid, "status"))["id"] not in (leaf, cid)
    await sync.command(sid, "cancel")


@postgres
@pytest.mark.parametrize("issue", [401, 403, 422, "cache", "profile"])
async def test_stop_and_recovery(flow, monkeypatch, issue):  # noqa: F811
    client, c = flow
    sid = await prepare(client, c, document())
    sync = c.vi_sync
    leaf = (await sync.command(sid, "start"))["cycle"]
    await sync.step()
    await sync.command(sid, "pause", cycle_id=leaf)
    cid = (await sync.command(sid, "adaptive", cycle_id=leaf))["cycle"]
    calls = []

    def stub(s, t, n, p, sort):
        calls.append((t, sort, p))
        if issue == 422:
            raise RejectedSearch(issue)
        if issue in (401, 403):
            raise SourceAccessError("Отказ", issue)
        return dict(products=[product(9091)])

    monkeypatch.setattr(c.vi, "search", stub)
    if issue == "profile":
        c.settings.vi_products_page_size -= 1
    if issue == "cache":

        async def crash(*args):
            raise RuntimeError("Обрыв")

        with monkeypatch.context() as m:
            m.setattr(sync, "finish_page", crash)
            with pytest.raises(RuntimeError):
                await sync.step()
        await sync.command(sid, "pause", cycle_id=cid)
        await sync.command(sid, "resume", cycle_id=cid)
    await sync.step()
    status = await sync.command(sid, "status", cycle_id=cid)
    assert len(calls) == (0 if issue == "profile" else 1)
    if issue == "cache":
        assert status["stats"]["cached_pages"] == 1
    elif issue == 422:
        assert status["stats"]["last_rejected"]["http"] == 422
    else:
        assert status["status"] == "failed"
    await sync.command(sid, "cancel", cycle_id=cid)
    assert (await sync.command(sid, "status"))["id"] == leaf
    await sync.command(sid, "cancel", cycle_id=leaf)


@postgres
async def test_reuse_and_new_observation(flow, monkeypatch):  # noqa: F811
    client, c = flow
    xml = document().replace(b"</categories>", b'<category id="5">Extra</category></categories>')
    sid = await prepare(client, c, xml)
    sync = c.vi_sync
    leaf = (await sync.command(sid, "start"))["cycle"]
    await sync.step()
    monkeypatch.setattr(c.vi, "search", lambda *_: dict(products=[product(9999)]))
    await sync.step()
    before = (await sync.command(sid, "status", cycle_id=leaf))["stats"]["last"]["term"]
    await sync.command(sid, "pause", cycle_id=leaf)
    cid = (await sync.command(sid, "adaptive", cycle_id=leaf))["cycle"]
    status = await sync.command(sid, "status", cycle_id=cid)
    assert status["stats"]["carried_pages"] == 1
    count = 0

    def changed(src, t, n, p, side):
        nonlocal count
        count += 1
        assert t != before
        return dict(products=[dict(product(9092), prices=dict(price=40 + count, basePrice=50))])

    monkeypatch.setattr(c.vi, "search", changed)
    await sync.step()
    await sync.step()
    assert count == 2
    await sync.command(sid, "pause", cycle_id=cid)
    async with c.engine.connect() as conn:
        assert (
            await conn.scalar(
                text("""SELECT v.wholesale_price FROM supplier_offers o
            JOIN offer_versions v ON v.id=o.current_version_id WHERE o.source_id=:sid AND o.source_item_key='9092'"""),
                dict(sid=sid),
            )
            == 42
        )
    assert (await sync.command(sid, "rollback", cycle_id=cid, skus=["9092"]))["withdrawn"] == 1
    await sync.command(sid, "cancel", cycle_id=cid)
    await sync.command(sid, "cancel", cycle_id=leaf)
