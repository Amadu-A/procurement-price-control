# tests/test_gazovik_postgres.py
"""Повторный импорт и проверяемый адресный возврат на изолированной базе."""

import os
from uuid import UUID

import pytest
from sqlalchemy import text

from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.supplier_details import apply, preview
from tests.test_gazovik_payment import content
from tests.test_postgres import consume, create_supplier, flow, ok, upload  # noqa: F401

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна изолированная БД"
)


async def test_gazovik_replay(flow):  # noqa: F811
    client, app = flow
    _, source = await create_supplier(client, "Газовое оборудование")
    key = source["id"]
    sid = UUID(key)
    ok(await client.patch("/api/v1/sources/" + key, json={"config": {"parser": "gazovik_xlsx"}}))

    async def publish(offset):
        job = await consume(app, ok(await upload(client, key, content(offset)), 202)["id"])
        assert job["status"] == "succeeded", job.get("error")

    await publish(0)
    await app.terms.pin()
    async with app.engine.begin() as conn:
        initial = await preview(conn, app, sid, "gazovik")
        assert not initial["changes"] and not initial["cards"]
        await conn.execute(
            text("""UPDATE products p SET name=o.source_details->>'name'
            FROM supplier_offers o WHERE o.product_id=p.id AND o.source_id=:sid"""),
            dict(sid=sid),
        )
        await conn.execute(
            text("""UPDATE supplier_offers SET original_name=source_details->>'name',
            source_details=NULL WHERE source_id=:sid"""),
            dict(sid=sid),
        )
        plan = await preview(conn, app, sid, "gazovik")
        assert plan["summary"]["names"] == 6
        await apply(conn, app, plan)
        assert not (await preview(conn, app, sid, "gazovik"))["changes"]
        with pytest.raises(Conflict):
            await apply(conn, app, plan)
        await apply(conn, app, plan, undo=True)
        assert plan["before"] == (await preview(conn, app, sid, "gazovik"))["before"]
        await apply(conn, app, plan)
    await publish(2)
    async with app.engine.begin() as conn:
        result = await preview(conn, app, sid, "gazovik")
        assert not result["changes"] and not result["cards"]
        assert [(r["id"], r["product_id"], r["version"]) for r in initial["rows"]] == [
            (r["id"], r["product_id"], r["version"]) for r in result["rows"]
        ]
