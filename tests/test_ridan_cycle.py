# tests/test_ridan_cycle.py
"""Смена редакций Ридан в изолированной БД. Подменены только часы, сайт и чтение формата."""

import json
import os
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256

import pytest
from sqlalchemy import select

from app.application.source_ports import SourceFormatError
from app.composition.container import Container
from app.infrastructure.database import jobs as job_store
from app.infrastructure.database import ridan_import, ridan_registration
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.schema import observations, offers, price_lists, versions
from app.infrastructure.sources import http
from app.infrastructure.sources.ridan import edition, publication
from tests.test_cnp_cycle import _consume, _queued
from tests.test_fiztech_postgres import db as db

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"),
    reason="Нужна отдельная PostgreSQL procurement_quality с применёнными миграциями",
)

# Не отправляем продление аренды в прошлое относительно реальных часов PostgreSQL.
TODAY = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
START = TODAY + timedelta(days=(2 - TODAY.weekday()) % 7 + 7)
SATURDAY = (START + timedelta(days=3)).replace(hour=3)
SWITCH = (SATURDAY + timedelta(days=1)).replace(hour=21)
PREVIOUS = (START - timedelta(days=14)).date().isoformat()
FUTURE = (SWITCH + timedelta(hours=3)).date().isoformat()
VALVE, PUMP, RELAY, EXTRA = "010R9911", "015R9922", "017R9933", "019R9944"


def _item(code, price, row=1, power="1"):
    return dict(
        code=code,
        name=f"Клапан Ридан {code}",
        model=code,
        original=code,
        group="Тест",
        unit="шт",
        status="numeric",
        currency="RUB",
        rub=price,
        gross=price,
        sheet="Модели",
        row=row,
        cell=f"B{row}",
        raw={},
        params=[dict(name="Мощность", value=power, unit="кВт", source=f"C{row}")],
    )


class Site:
    def __init__(self):
        self.moment = START
        self.parsed = Counter()
        self.calls = Counter()
        self.files = {}
        self.reject = set()
        self.put("thermal_pdf", "main.pdf", [_item(VALVE, "123")])
        self.put("thermal_zip", "main.zip", [_item(VALVE, "123")])
        self.put("floor_heat", "other.pdf", [_item(PUMP, "435"), _item(RELAY, "57", 2)])

    def put(self, key, name, rows, stamp=PREVIOUS):
        entry = dict(
            key=key,
            title="Проверка " + key,
            section_id="1",
            section="Автоматика",
            url="https://ridan.ru/files/" + name,
            stamp=stamp,
        )
        self.files[name] = (entry, json.dumps([key, rows], sort_keys=True).encode())

    def discover(self):
        return [dict(entry) for entry, _ in self.files.values()]

    def fetch(self, client, entry):
        name = entry["url"].split("/")[-1]
        self.calls[name] += 1
        if name in self.reject:
            raise SourceFormatError("Вместо прайса получен HTML", 200)
        _, body = self.files[name]
        fmt = name.rsplit(".", 1)[-1]
        digest = sha256(body).hexdigest()
        client.directory.mkdir(parents=True, exist_ok=True)
        (client.directory / f"{digest}.{fmt}").write_bytes(body)
        return dict(
            entry,
            filename=name,
            final_url=entry["url"],
            sha256=digest,
            format=fmt,
            size=len(body),
            received_at=self.moment.isoformat(),
            http_status=200,
            etag=None,
            last_modified=None,
            attempts=1,
            retries=[],
        )

    def parse(self, key, paths):
        self.parsed[key] += 1
        if key == "thermal":
            if paths.keys() != edition.PAIR:
                raise SourceFormatError("Получена неполная пара")
            if (
                json.loads(paths["thermal_zip"].read_bytes())[1]
                != json.loads(paths["thermal_pdf"].read_bytes())[1]
            ):
                raise SourceFormatError("Разные редакции ZIP и PDF")
        rows = json.loads(next(iter(paths.values())).read_bytes())[1]
        return dict(date=None, rows=rows, links=[], report={"rows": len(rows)})


@pytest.fixture
def site(monkeypatch):
    site = Site()
    for module in (job_store, ridan_registration, ridan_import):
        monkeypatch.setattr(module, "now", lambda: site.moment)
    monkeypatch.setattr(http, "PinnedTransport", lambda: pytest.fail("Запрос к поставщику"))
    monkeypatch.setattr(publication.Client, "discover", lambda _: site.discover())
    monkeypatch.setattr(
        publication.Client, "fetch", lambda client, entry: site.fetch(client, entry)
    )
    monkeypatch.setattr(edition, "parse", site.parse)
    return site


async def _start(c, conn):
    ids = await ridan_registration.register(c.jobs, "Europe/Moscow")
    sid = ids["source_id"]
    assert await _queued(conn, sid) == [ids["job_id"]]
    assert await c.jobs.enqueue(sid, "operator") == ids["job_id"]
    with pytest.raises(Conflict):
        await c.jobs.enqueue(sid, "operator", idempotency_key="spec-test")
    assert (await c.catalog.get_source(sid))["next_refresh_at"] == SATURDAY
    await _consume(c, conn, ids["job_id"])
    assert not await _queued(conn, sid)
    assert not (await ridan_registration.register(c.jobs, "Europe/Moscow"))["job_id"]
    return sid


async def _refresh(c, conn, sid):
    await _consume(c, conn, await c.jobs.enqueue(sid, "operator"))
    return await c.catalog.get_source(sid)


async def _active(conn, sid):
    table = (
        select(
            offers.c.supplier_article,
            offers.c.id,
            offers.c.product_id,
            offers.c.current_version_id,
            versions.c.listed_price,
        )
        .select_from(offers.join(versions, versions.c.id == offers.c.current_version_id))
        .where(offers.c.source_id == sid, offers.c.is_available_in_source)
    )
    rows = (await conn.execute(table)).mappings().all()
    result = {r["supplier_article"]: r for r in rows}
    assert len(result) == len(rows)
    return result


async def _summary(conn, sid):
    query = select(price_lists.c.summary).where(
        price_lists.c.source_id == sid, price_lists.c.is_current
    )
    return (await conn.execute(query)).scalar_one()["ridan_editions"]


async def test_pending_restart_manual_and_planned_refresh_share_one_job(db, site):
    c, conn = db
    site.put("floor_heat", "future.pdf", [_item(PUMP, "525"), _item(RELAY, "57", 2)], FUTURE)
    sid = await _start(c, conn)
    before = await _active(conn, sid)
    assert set(before) == {PUMP, RELAY, VALVE} and before[PUMP]["listed_price"] == 435
    assert (await c.catalog.get_source(sid))["config"]["ridan_pending"] == FUTURE
    assert site.parsed == {"thermal": 1, "floor_heat": 2}
    site.moment = SATURDAY
    await c.jobs.schedule_due()
    [scheduled] = await _queued(conn, sid)
    assert await c.jobs.enqueue(sid, "operator") == scheduled
    await c.jobs.schedule_due()
    await _consume(c, conn, scheduled)
    assert site.parsed == {"thermal": 1, "floor_heat": 2}
    assert await _active(conn, sid) == before
    assert len(await c.catalog.snapshots(sid)) == 1
    assert (await c.catalog.get_source(sid))["next_refresh_at"] == SWITCH
    site.moment = SWITCH - timedelta(minutes=1)
    await c.jobs.schedule_due()
    assert not await _queued(conn, sid)
    del site.files["other.pdf"]
    c = Container(c.settings)
    site.moment = SWITCH
    await c.jobs.schedule_due()
    [scheduled] = await _queued(conn, sid)
    await _consume(c, conn, scheduled)
    after = await _active(conn, sid)
    assert after[PUMP]["listed_price"] == 525
    assert after[PUMP]["id"] == before[PUMP]["id"]
    assert after[VALVE] == before[VALVE]
    assert len(await c.catalog.snapshots(sid)) == 2
    source = await c.catalog.get_source(sid)
    assert not source["config"].get("ridan_pending")
    assert source["next_refresh_at"] == SATURDAY + timedelta(days=7)
    assert not await _queued(conn, sid)


async def test_same_url_new_price_and_code_withdrawal_and_return(db, site):
    c, conn = db
    # Меняем одно изделие из шести, не ослабляя штатный контроль полноты 80 %.
    stable = [_item(VALVE, "123"), *[_item(f"010R992{i}", "42", i) for i in range(2, 5)]]
    site.put("thermal_pdf", "main.pdf", stable)
    site.put("thermal_zip", "main.zip", stable)
    sid = await _start(c, conn)
    before = await _active(conn, sid)
    site.moment += timedelta(hours=1)
    site.put("floor_heat", "other.pdf", [_item(PUMP, "449"), _item(EXTRA, "18", 2)])
    await _refresh(c, conn, sid)
    revised = await _active(conn, sid)
    assert set(revised) == (set(before) - {RELAY}) | {EXTRA}
    assert revised[VALVE] == before[VALVE]
    assert revised[PUMP]["product_id"] == before[PUMP]["product_id"]
    assert revised[PUMP]["listed_price"] == 449
    assert revised[PUMP]["current_version_id"] != before[PUMP]["current_version_id"]
    assert {v["listed_price"] for v in await c.catalog.history(revised[PUMP]["id"])} == {
        Decimal("435"),
        Decimal("449"),
    }
    site.moment += timedelta(hours=1)
    site.put("floor_heat", "other.pdf", [_item(PUMP, "449", power="2"), _item(RELAY, "57", 2)])
    await _refresh(c, conn, sid)
    returned = await _active(conn, sid)
    assert set(returned) == set(before)
    assert returned[RELAY]["id"] == before[RELAY]["id"]
    facts = await conn.scalar(
        select(observations.c.original_payload["param"])
        .join(price_lists, price_lists.c.id == observations.c.price_list_id)
        .where(price_lists.c.is_current, observations.c.offer_id == returned[PUMP]["id"])
    )
    assert any(p["name"] == "Мощность" and p["value"] == "2" for p in facts)
    assert site.parsed == {"thermal": 1, "floor_heat": 3}
    assert site.calls["other.pdf"] == 3


@pytest.mark.parametrize("defect", ["html", "missing_zip", "incompatible_zip"])
async def test_partial_update_never_switches_half_of_pair(db, site, defect):
    c, conn = db
    sid = await _start(c, conn)
    before = await _active(conn, sid)
    current = await _summary(conn, sid)
    site.put("thermal_pdf", "main.pdf", [_item(VALVE, "777")])
    if defect == "missing_zip":
        del site.files["main.zip"]
    elif defect == "html":
        site.reject.add("main.zip")
    site.put("floor_heat", "other.pdf", [_item(PUMP, "495"), _item(RELAY, "57", 2)])
    site.moment += timedelta(hours=1)
    source = await _refresh(c, conn, sid)
    after = await _active(conn, sid)
    assert after[VALVE] == before[VALVE] and after[PUMP]["listed_price"] == 495
    assert (await _summary(conn, sid))["thermal"]["signature"] == current["thermal"]["signature"]
    assert source["last_error"]
    assert any(
        r["key"] == "thermal_pdf" and r["status"] == "error"
        for r in source["config"]["ridan_status"]
    )
    site.reject.clear()
    site.put("thermal_zip", "main.zip", [_item(VALVE, "777")])
    site.moment += timedelta(hours=1)
    source = await _refresh(c, conn, sid)
    assert not source["last_error"]
    assert (await _active(conn, sid))[VALVE]["listed_price"] == 777


async def test_moved_document_and_reduced_coverage_keep_previous_prices(db, site):
    c, conn = db
    sid = await _start(c, conn)
    before = await _active(conn, sid)
    del site.files["other.pdf"]
    site.put("floor_heat", "moved.pdf", [_item(PUMP, "435"), _item(RELAY, "57", 2)])
    site.moment += timedelta(hours=1)
    source = await _refresh(c, conn, sid)
    assert await _active(conn, sid) == before
    assert site.parsed == {"thermal": 1, "floor_heat": 1}
    assert any(r["url"].endswith("moved.pdf") for r in source["config"]["ridan_status"])
    site.put("floor_heat", "moved.pdf", [_item(PUMP, "999")])
    site.moment += timedelta(hours=1)
    source = await _refresh(c, conn, sid)
    assert source["last_error"] and await _active(conn, sid) == before


async def test_restore_one_series_preserves_independent_changes(db, site):
    from app.infrastructure.database.ridan_state import restore

    c, conn = db
    sid = await _start(c, conn)
    original = await conn.scalar(select(price_lists.c.id).where(price_lists.c.source_id == sid))
    before = await _active(conn, sid)
    for k, filename in (("thermal_pdf", "main.pdf"), ("thermal_zip", "main.zip")):
        site.put(k, filename, [_item(VALVE, "771")])
    site.put("floor_heat", "other.pdf", [_item(PUMP, "511"), _item(RELAY, "57", 2)])
    site.moment += timedelta(hours=1)
    await _refresh(c, conn, sid)
    changed = await _active(conn, sid)
    assert changed[VALVE]["listed_price"] == 771
    site.moment += timedelta(hours=1)
    await _consume(c, conn, await restore(c.jobs, original, "thermal"))
    result = await _active(conn, sid)
    assert result[PUMP] == changed[PUMP]
    assert result[VALVE]["id"] == before[VALVE]["id"]
    assert result[VALVE]["listed_price"] == 123
    assert site.calls["main.pdf"] == 2
