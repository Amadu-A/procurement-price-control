# tests/test_metallservis_archive.py
"""Сверка по десяти оригиналам. Для записи нужна только отдельная тестовая БД."""

import json
import os
from collections import Counter
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import text

from app.application.source_ports import SourceFormatError
from app.application.specification_name_matching import search_plans
from app.domain.specification_inputs import prepare
from app.infrastructure.database.enrichment_inputs import next_products
from app.infrastructure.database.metallservis_registration import register
from app.infrastructure.sources.metallservis import edition, publication
from tests.test_cnp_cycle import _consume
from tests.test_fiztech_postgres import db as db

ROOT = Path("examples/Metallservis_Codex")


@pytest.fixture
def package(settings):
    path = ROOT / "examples/metserv.zip"
    if not path.is_file():
        pytest.skip("Нет коммерческого примера московского архива")
    data = path.read_bytes()
    manifest = json.loads((ROOT / "controls/manifest.json").read_text("utf-8-sig"))
    members = {
        n: dict(sha256=sha256(b).hexdigest(), size=len(b))
        for n, b in publication.unpack(data, settings).items()
    }
    assert sha256(data).hexdigest() == manifest["sha256"]
    assert {k: m["sha256"] for k, m in members.items()} == {
        m["file"]: m["sha256"] for m in manifest["members"]
    }
    return path, dict(
        final_url="https://mc.ru/prices/metserv.zip", stamp="2026-12-28", members=members
    )


def test_archive_products_and_price_sets(settings, package):
    path, meta = package
    reports = []
    parsed = edition.read(path, meta, {}, settings, reports)
    assert len(reports) == 10
    assert parsed.counts["variants"] == 16714 and parsed.counts["source_rows"] == 13271
    assert sum(x["continuations"] for x in reports) == 395 and parsed.counts["zeroes"] == 42
    assert len({r["source_key"] for r in parsed.rows}) == 11460
    assert parsed.counts["multiple"] == 2607 and parsed.counts["priced_rows"] == 8818
    for r in parsed.rows:
        t = r["raw"]["source_terms"]
        if t["series"] == "listovojprokat" and t["cell"] == "A12":
            assert (
                t["prices"] == ["55990", "58990", "59990"] and r["values"]["listed_price"] is None
            )
        if t["series"] == "listovojprokat" and t["cell"] == "F284":
            assert {"F284", "A291"} <= {o["address"] for o in t["occurrences"]}
    assert not any(r["values"].get("mpn") or r["values"].get("article") for r in parsed.rows)
    with pytest.raises(SourceFormatError, match="сокращение"):
        edition.read(
            path, meta, {"series": [dict(reports[0], items=reports[0]["items"] * 2)]}, settings, []
        )


@pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна изолированная PostgreSQL"
)
async def test_original_publication_postgres(db, package, monkeypatch):
    c, conn = db
    path, _ = package
    calls = Counter()

    def fetch(client, url, *, page):
        calls["page" if page else "zip"] += 1
        data = (ROOT / "examples/price_msk_fragment.txt" if page else path).read_bytes()
        return data, dict(
            url=url,
            final_url=url,
            received_at="2026-12-28T15:00:00+00:00",
            http_status=200,
            sha256=sha256(data).hexdigest(),
            size=len(data),
        )

    monkeypatch.setattr(publication._Client, "_get", fetch)
    ids = await register(c.jobs, "Europe/Moscow")
    sid = ids["source_id"]
    await _consume(c, conn, ids["job_id"])
    await _consume(c, conn, await c.jobs.enqueue(sid, "operator"))
    assert calls == {"page": 2, "zip": 2}
    assert not await next_products(conn, None, 1, ids["supplier_id"])
    record = (
        await conn.execute(
            text("""
      select count(*), count(distinct o.product_id), count(distinct o.id),count(v.listed_price)
      from supplier_offers o join offer_versions v on v.offer_id=o.id
      where o.source_id=:sid"""),
            {"sid": sid},
        )
    ).one()
    assert tuple(record) == (11460, 11460, 11460, 8818)
    result = await c.catalog.search("Ст3 н/обр 2 мм", ids["supplier_id"], None, sid, 1, 100)
    assert any(
        "Г/К ОБЫЧ КАЧЕСТВА" in item["name"] and item["price_from"] is None
        for item in result["items"]
    )
    plans = {}
    for i, caption in enumerate(["Труба ВГП Ду15 стенка 2 мм", "Труба профильная 30x20x1,2 мм"]):
        row = dict(row_id=i, name=caption, unit="теор.т" if not i else "т", quantity="2")
        _, words = search_plans(row, prepare(row, []))[""]
        plans[str(i)] = ([], dict(anchors=[], metallservis_tube=words["metallservis_tube"]))
    hits = await c.spec_catalog.additional_candidates(plans)
    assert hits["0"] and hits["1"] and not set(hits["0"]) & set(hits["1"])
    for i in ("0", "1"):
        cards = await c.spec_catalog.cards(hits[i], structured=True)
        assert cards
        for card in cards.values():
            params = card["offer_facts"][0]["metallservis"]["params"]
            assert all(
                any(f.items() <= p.items() for p in params)
                for f in plans[i][1]["metallservis_tube"]
            )
