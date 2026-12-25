# tests/test_vi_roots.py
"""Переключение уровней дополнения и доказательства покрытия московского XML."""

import httpx
import pytest
from sqlalchemy import text
from test_postgres import consume, ok
from test_postgres import flow as flow
from test_vi_openapi import XML, archive, quoted
from test_vi_products import drain_test_index, postgres
from test_vi_weekly import prepare

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.application.vi_products import RejectedSearch
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.sources.vseinstrumenti.sections import root_nodes, section_rows


def test_roots_and_explicit_container():
    nodes = {
        "1": (None, "Каталог"),
        "2": ("1", "Tools"),
        "3": ("1", "Tools"),
        "4": ("2", "Tools"),
        "5": ("4", "Parts"),
    }
    rows = section_rows(nodes)
    mapped, head = root_nodes(rows, {"2": 1, "5": 2})
    assert head == "1" and {r["root"] for r in mapped} == {"2", "3"}
    assert {r["term"] for r in mapped} == {"Tools"}
    assert {r["node"] for r in mapped if r["leaf"]} == {"3", "5"}
    assert next(r for r in mapped if r["node"] == "5")["branch"] == "4"
    simple, head = root_nodes(rows, {"1": 1})
    assert not head and {r["root"] for r in simple} == {"1"}
    assert root_nodes(section_rows({**nodes, "1": (None, "Пила")}), {})[1] is None
    with pytest.raises(SourceFormatError):
        root_nodes(rows[1:], {})
    with pytest.raises(SourceFormatError):
        root_nodes(rows + [rows[0]], {})


def document():
    return XML.replace(
        b"</categories>",
        b'<category id="3">Tools</category><category id="4">Other</category></categories>',
    ).replace(b"<name>Second", b"<categoryId>1</categoryId><name>Second")


def product(n):
    return quoted(81, 7) | dict(
        sku=str(n), productCode=f"part-{n}", name=f"Fixture {n}", deliveryDates={}
    )


async def trial(flow, monkeypatch, *, size=40):
    client, c = flow
    sid = await prepare(client, c, document())
    c.settings.vi_products_page_size = size
    sync = c.vi_sync
    base = (await sync.command(sid, "start"))["cycle"]
    await sync.step()
    monkeypatch.setattr(c.vi, "search", lambda *_: dict(products=[product(11001)] * size))
    await sync.step()
    await sync.command(sid, "pause")
    job = await sync.command(sid, "roots", cycle_id=base)
    assert job["roots"] == 3 and job["phrases"] == 2
    root = job["cycle"]
    assert (await sync.command(sid, "status", cycle_id=base))["status"] == "standby"
    with pytest.raises(Conflict):
        await sync.command(sid, "resume", cycle_id=base)
    assert await sync.claim() is None
    await sync.command(sid, "resume", cycle_id=root)
    return c, sid, base, root


async def finish(c, sid, root):
    for _ in range(20):
        await drain_test_index(c)
        await c.vi_sync.step(pipeline=True)
        status = await c.vi_sync.command(sid, "status", cycle_id=root)
        if status["status"] in ("partial", "succeeded", "failed"):
            return status
    raise AssertionError(status)


@postgres
@pytest.mark.parametrize("size", [0, 39, 40, 41, 636, 10000, 10041])
async def test_visible_end_never_limits_full_page(flow, monkeypatch, size):  # noqa: F811
    c, sid, base, root = await trial(flow, monkeypatch)
    calls = []

    def search(s, term, limit, pos, sort):
        assert sort == "asc"
        calls.append((term, pos))
        items = (
            []
            if term == "Other"
            else [
                quoted(1, 0) | dict(sku=str(30000 + i), deliveryDates={})
                for i in range(pos, min(pos + limit, size))
            ]
        )
        return dict(products=items)

    monkeypatch.setattr(c.vi, "search", search)
    result = await finish(c, sid, root)
    assert result["status"] == "partial"
    assert set(calls[:2]) == {("Tools", 0), ("Other", 0)}
    assert [p for t, p in calls if t == "Tools"] == list(range(0, size + 1, 40))
    compare = result["stats"]["coverage"]
    assert compare["totals"]["skus"] == size
    assert compare["totals"]["missing"] == 1
    assert compare["prior_leaves"]["leaf_missed"] == 1
    tools = next(t for t in compare["branches"] if t["root"] == "1")
    assert tools["outcome"] == (
        "round_boundary" if size == 10000 else "checked" if size else "empty"
    )
    assert tools["xml"] == 2
    assert (await c.vi_sync.command(sid, "status"))["id"] == base
    async with c.engine.connect() as conn:
        assert await conn.scalar(
            text("""SELECT b.checked_at=(o.vi_state->>'checked_at')::timestamptz
         AND o.is_available_in_source AND NOT (o.vi_state ? 'unconfirmed')
         FROM vi_root_baseline b JOIN supplier_offers o ON o.id=b.offer_id
         WHERE b.cycle_id=:cid AND b.sku='11001'"""),
            dict(cid=root),
        )
    await c.vi_sync.step()
    assert calls[-1][1] == 40
    await c.vi_sync.command(sid, "cancel")


@postgres
async def test_union_prior_offer_in_another_root_and_next_week(flow, monkeypatch):  # noqa: F811
    c, sid, base, root = await trial(flow, monkeypatch)

    def search(s, term, limit, pos, sort):
        assert sort == "asc"
        assert term in {"Tools", "Other"} and not pos
        return dict(
            products=[product(11001), quoted()]
            if term == "Other"
            else [quoted() | dict(sku="0002")]
        )

    monkeypatch.setattr(c.vi, "search", search)
    result = await finish(c, sid, root)
    assert result["status"] == "succeeded", result["stats"].get("coverage")
    assert result["stats"]["decision"] == "roots"
    comp = result["stats"]["coverage"]
    assert comp["totals"]["found"] == 1 and comp["totals"]["xml_hits"] == 2
    assert comp["branches"][0]["via_other"] == 1
    assert (await c.vi_sync.command(sid, "status", cycle_id=base))["status"] == "superseded"
    sync = c.vi_sync
    await sync.command(sid, "start")
    await sync.step()
    repeat = await sync.command(sid, "status")
    assert repeat["stats"]["mode"] == "roots" and repeat["stats"]["pages"] == 0
    await sync.command(sid, "pause")
    returned = await sync.command(sid, "return-leaves", cycle_id=repeat["id"])
    assert returned["status"] == "paused" and str(returned["cycle"]) == repeat["stats"]["fallback"]
    await sync.command(sid, "cancel")


@postgres
@pytest.mark.parametrize("issue", ["reject", "repeat", "auth", "gap", "crash"])
async def test_root_failure_and_recovery(flow, monkeypatch, issue):  # noqa: F811
    c, sid, base, root = await trial(flow, monkeypatch, size=2)
    sync = c.vi_sync
    calls = []

    def search(s, t, n, p, sort):
        assert sort == "asc"
        calls.append((t, p))
        if issue == "auth":
            raise SourceAccessError("Отказ", 403)
        if t == "Other":
            return dict(products=[])
        if p and issue == "reject":
            raise RejectedSearch(400)
        return dict(products=[product(15001), product(15002)] if not p or issue == "repeat" else [])

    monkeypatch.setattr(c.vi, "search", search)
    if issue == "gap":
        async with c.engine.begin() as conn:
            await conn.execute(
                text("UPDATE vi_queries SET position=2 WHERE plan_id=:cid AND term='Tools'"),
                dict(cid=root),
            )
    if issue == "crash":

        async def fail(*args):
            raise RuntimeError("Остановка")

        with monkeypatch.context() as m:
            m.setattr(sync, "finish_page", fail)
            with pytest.raises(RuntimeError):
                await sync.step()
        await sync.command(sid, "resume")
    result = await finish(c, sid, root)
    if issue == "auth":
        assert result["status"] == "failed" and len(calls) == 1
        assert (await sync.command(sid, "status", cycle_id=base))["status"] == "standby"
        await sync.command(sid, "cancel")
    else:
        assert result["status"] == "partial"
        assert len(calls) == len(set(calls))
        if issue == "crash":
            assert result["stats"]["cached_pages"] == 1
        else:
            assert (
                result["stats"]["last_incomplete"]["reason"]
                == dict(reject="http_400", repeat="repeated", gap="gap")[issue]
            )
    await sync.command(sid, "cancel")


@postgres
@pytest.mark.parametrize("fresh", [False, True])
async def test_xml_always_supersedes_trial_and_standby(flow, monkeypatch, fresh):  # noqa: F811
    client, c = flow
    _, sid, base, root = await trial(flow, monkeypatch)
    c.import_store.vi_sync_enabled = True
    sync = c.vi_sync
    c.vi.transport = lambda: httpx.MockTransport(
        lambda r: httpx.Response(
            200,
            content=archive(document().replace(b"11:15:00", b"11:16:00") if fresh else document()),
        )
    )
    reply = ok(await client.post(f"/api/v1/sources/{sid}/refresh"), 202)
    assert not await sync.claim()
    job = await consume(c, reply["id"])
    assert job["status"] == "succeeded"
    for job_id in (base, root):
        assert (await sync.command(sid, "status", cycle_id=job_id))["status"] == "superseded"
    current = await sync.command(sid, "status")
    assert str(current["id"]) == job["progress"]["products_cycle"]
    assert current["id"] not in (base, root) and not current["stats"]
    await sync.command(sid, "cancel")
