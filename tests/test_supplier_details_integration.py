# tests/test_supplier_details_integration.py
"""Повтор выпуска VALTEC с пропуском варианта, защита соседей, контрольный возврат."""

import os
from uuid import UUID

import pytest
from sqlalchemy import text

from app.application.source_ports import SourceDownload
from app.domain import valtec
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.supplier_details import apply, preview
from tests.test_postgres import consume, create_supplier, flow, ok  # noqa:F401
from tests.test_supplier_details import CODE, EXPECTED, VARIANT, example

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Требуется изолированная БД"
)


async def test_public_replay(flow, monkeypatch):  # noqa:F811
    client, app = flow
    _, source = await create_supplier(client, "Публичная таблица")
    key = source["id"]
    sid = UUID(key)
    url = "https://valtec.ru/document/price.html"
    ok(
        await client.patch(
            "/api/v1/sources/" + key,
            json={"url": url, "full_catalog": False, "enabled": True, "config": {}},
        )
    )

    async def publish(day, variant):
        def download(source, target, conditional):
            target.write_bytes(example(variant, day))
            return SourceDownload(
                f"https://valtec.ru/document/valtec-full-price-2026-12-{day}.xlsx"
            )

        monkeypatch.setattr(app.downloader, "download", download)
        job = await consume(app, ok(await client.post(f"/api/v1/sources/{key}/refresh"), 202)["id"])
        assert job["status"] == "succeeded", job.get("error")

    await publish("03", VARIANT)
    await publish("18", None)
    async with app.engine.begin() as conn:
        initial = await preview(conn, app, sid, "valtec")
        control = [r for r in initial["rows"] if r["article"] == CODE]
        assert len(control) == 2 and sum(r["active"] for r in control) == 1
        assert all(r["name"] == EXPECTED for r in control)
        assert not initial["changes"] and not initial["cards"]
        await conn.execute(
            text("""UPDATE products p SET name=o.source_details->>'name'
            FROM supplier_offers o WHERE o.product_id=p.id AND o.source_id=:sid"""),
            dict(sid=sid),
        )
        await conn.execute(
            text("""UPDATE supplier_offers SET original_name=source_details->>'name',
            source_details=NULL,is_available_in_source=true WHERE source_id=:sid"""),
            dict(sid=sid),
        )
        with monkeypatch.context() as first:
            first.setattr(valtec, "parameters", lambda name, variant: [])
            plan = await preview(conn, app, sid, "valtec")
            assert plan["summary"]["disabled"] == 1
            await apply(conn, app, plan)
        facts = await preview(conn, app, sid, "valtec")
        assert facts["changes"] and not facts["cards"]
        await apply(conn, app, facts)
        assert not (await preview(conn, app, sid, "valtec"))["changes"]
        with pytest.raises(Conflict, match="устарел"):
            await apply(conn, app, plan, undo=True)
        await apply(conn, app, facts, undo=True)
        await apply(conn, app, plan, undo=True)
        assert plan["before"] == (await preview(conn, app, sid, "valtec"))["before"]
        await apply(conn, app, await preview(conn, app, sid, "valtec"))
    await publish("24", VARIANT)
    async with app.engine.connect() as conn:
        result = await preview(conn, app, sid, "valtec")
        assert not result["changes"] and result["summary"]["active"] == 3
        assert [(r["id"], r["product_id"], r["version"]) for r in initial["rows"]] == [
            (r["id"], r["product_id"], r["version"]) for r in result["rows"]
        ]
