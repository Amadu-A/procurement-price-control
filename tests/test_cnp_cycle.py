# tests/test_cnp_cycle.py
"""Загрузка CNP в изолированную PostgreSQL с проверкой реальной очереди и календаря."""

import os
from collections import Counter
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, insert, select

from app.application.source_ports import SourceFormatError
from app.composition.container import Container
from app.domain import cnp
from app.infrastructure.database import jobs as job_store
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.schema import (
    jobs,
    offers,
    outbox,
    price_lists,
    sources,
    suppliers,
    versions,
)
from app.infrastructure.sources import http
from app.infrastructure.sources.cnp import publication, retail, spares
from tests.test_fiztech_postgres import db as db

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"),
    reason="Нужна отдельная PostgreSQL procurement_quality с применёнными миграциями",
)

NOV = "2026-11-01"
JAN = "2027-01-04"
FIRST = datetime(2026, 12, 28, 12, tzinfo=UTC)
SATURDAY = datetime(2027, 1, 2, tzinfo=UTC)
SWITCH = datetime(2027, 1, 3, 21, tzinfo=UTC)
COLD, HOT = "CDM1-2FSWPC", "CDM1-2FSWPR"


class Site:
    """На границах транспорта и парсера используем согласованные синтетические файлы."""

    def __init__(self, xlsx):
        self.moment = FIRST
        self.discovery = 0
        self.calls = Counter()
        self.parsed = Counter()
        self.listing = {
            cnp.RETAIL: {
                JAN: {"xlsx": cnp.BASE + "jan.xlsx", "pdf": cnp.BASE + "jan.pdf"},
                NOV: {"pdf": cnp.BASE + "nov.pdf", "xlsx": cnp.BASE + "nov.xlsx"},
            },
            cnp.SPARES: {NOV: {"xlsx": cnp.BASE + "parts.xlsx"}},
        }
        self.tariffs = {NOV: ("415", "435"), JAN: ("427", "448")}
        self.part_price = "12.7501"
        self.bad = None
        self.files = {}
        self.xlsx = xlsx
        for filename in ("parts.xlsx", "nov.xlsx", "jan.xlsx"):
            self.files[filename] = xlsx([[filename, 1]])
        pdf = Path("tests/fixtures/price.pdf").read_bytes()
        for filename in ("nov.pdf", "jan.pdf"):
            self.files[filename] = pdf.replace(b"%%EOF", b"% " + filename.encode() + b"\n%%EOF")

    def discover(self):
        self.discovery += 1
        return deepcopy(self.listing)

    def fetch(self, client, url, fmt, previous=None):
        name = url.rsplit("/", 1)[1]
        assert name.endswith("." + fmt)
        self.calls[name] += 1
        body = self.files[name]
        digest = sha256(body).hexdigest()
        client.directory.mkdir(parents=True, exist_ok=True)
        path = client.directory / f"{digest}.{fmt}"
        if not path.exists():
            path.write_bytes(body)
        if previous and previous.get("sha256") == digest:
            return deepcopy(previous)
        return dict(
            filename=name,
            url=url,
            size=len(body),
            sha256=digest,
            etag=None,
            last_modified=None,
            received_at=self.moment.isoformat(),
        )

    def equipment(self, pdf, xlsx, effective, report):
        stamp = effective.isoformat()
        prefix = "nov" if stamp == NOV else "jan"
        assert pdf.read_bytes() == self.files[prefix + ".pdf"]
        assert xlsx.read_bytes() == self.files[prefix + ".xlsx"]
        self.parsed[stamp] += 1
        report.update(
            sections={"CDM": dict(title="CDM насосы", offers=2)},
            pages={"3": dict(models=1, variants=2, numeric=2)},
            counts={"numeric": 2},
            offers=2,
            excluded=[],
            differences=[],
            options=[],
        )
        for article, value, col in zip((COLD, HOT), self.tariffs[stamp], ("C", "F"), strict=True):
            if article == HOT and self.bad == stamp:
                raise SourceFormatError("CNP · повреждена вторая часть таблицы")
            terms = dict(
                cnp=True,
                section="CDM насосы",
                page=3,
                sheet="CDM",
                table=2,
                cell=col + "4",
                conditions=[],
                limits={"Максимальная мощность": "до 200 кВт"},
                stock_program_mark="v" if article == COLD else "",
            )
            yield dict(
                sheet=f"CDM · {col}",
                row=4,
                source_key=cnp.RETAIL + ":" + sha256(article.encode()).hexdigest(),
                primary=True,
                values=dict(
                    name="Насос CNP " + article,
                    article=article,
                    brand="CNP",
                    model="CDM1-2",
                    listed_price=value,
                    retail_price=value,
                    currency="USD",
                    vat_mode="included",
                    price_flags={"listed_price": "numeric"},
                ),
                raw=dict(
                    cnp=True,
                    source_terms=terms,
                    param=[
                        dict(name="Мощность", value="0.37", unit="кВт"),
                        dict(
                            name="Температура рабочей среды",
                            value="-15…+70" if article == COLD else "-15…+120",
                            unit="°C",
                        ),
                    ],
                    quote=dict(price=value, cell=terms["cell"], status="numeric"),
                ),
            )

    def parts(self, xlsx, effective, report):
        assert effective.isoformat() == NOV and xlsx.read_bytes() == self.files["parts.xlsx"]
        self.parsed["parts"] += 1
        report.update(unique_items=1, excluded=[], sheets=[], totals={"numeric": 1}, conflicts=[])
        yield dict(
            sheet="Вал",
            row=8,
            source_key=cnp.SPARES + ":" + sha256(b"part").hexdigest(),
            primary=True,
            values=dict(
                name="Вал для CDM1-2",
                brand="CNP",
                article=None,
                model=None,
                currency="USD",
                vat_mode="unknown",
                listed_price=self.part_price,
                retail_price=self.part_price,
                price_flags={"listed_price": "numeric"},
            ),
            raw=dict(
                cnp=True,
                supplier_code="00073",
                param=[dict(name="Применимость", value="CDM1-2", unit=None)],
                source_terms=dict(
                    cnp=True,
                    section="Вал",
                    sheet="Вал",
                    row=8,
                    conditions=[],
                    supplier_code="00073",
                    price_kind="number_positive",
                ),
            ),
        )


@pytest.fixture
def site(monkeypatch, xlsx):
    from app.infrastructure.database import cnp_import, cnp_registration

    page = Site(xlsx)
    page.register = cnp_registration.register
    monkeypatch.setattr(cnp_import, "now", lambda: page.moment)
    monkeypatch.setattr(cnp_registration, "now", lambda: page.moment)
    monkeypatch.setattr(job_store, "now", lambda: page.moment)
    monkeypatch.setattr(http, "PinnedTransport", lambda: pytest.fail("Запрос к поставщику"))
    monkeypatch.setattr(publication.Client, "discover", lambda _: page.discover())

    def fetch(client, url, fmt, previous=None):
        return page.fetch(client, url, fmt, previous)

    monkeypatch.setattr(publication.Client, "fetch", fetch)
    monkeypatch.setattr(retail, "parse", page.equipment)
    monkeypatch.setattr(spares, "parse", page.parts)
    return page


async def _queued(conn, ident):
    return list(
        await conn.scalars(
            select(jobs.c.id).where(
                jobs.c.source_id == ident, jobs.c.status == "queued", jobs.c.kind == "refresh"
            )
        )
    )


async def _consume(c, conn, ident):
    assert await conn.scalar(select(outbox.c.job_id).where(outbox.c.job_id == ident)) == ident
    # Для аренды сопоставляем время с PostgreSQL. Дата редакции берётся из cnp_import.now.
    with patch.object(job_store, "now", lambda: datetime.now(UTC)):
        job, source = await c.jobs.claim(ident)
    assert job["kind"] == "refresh" and await c.jobs.claim(ident) is None
    await c.import_price.execute(job, source, c.jobs.progress)
    result = await c.jobs.get(ident)
    assert result["status"] == "succeeded", result["error"]
    return result["progress"]


async def _cycle(c, conn, ids, ident):
    await _consume(c, conn, ident)
    [follow] = await _queued(conn, ids["spares_id"])
    await _consume(c, conn, follow)
    assert not await _queued(conn, ids["source_id"])
    assert not await _queued(conn, ids["spares_id"])


async def _current(conn, ids, prices, part_price="12.7501"):
    rows = (
        (
            await conn.execute(
                select(
                    offers.c.id,
                    offers.c.source_id,
                    offers.c.product_id,
                    offers.c.current_version_id,
                    offers.c.supplier_article,
                    versions.c.currency,
                    versions.c.retail_price,
                    versions.c.listed_price,
                    versions.c.wholesale_price,
                    versions.c.source_terms,
                    versions.c.price_unit,
                )
                .select_from(offers.join(versions, versions.c.id == offers.c.current_version_id))
                .where(offers.c.supplier_id == ids["supplier_id"], offers.c.is_available_in_source)
            )
        )
        .mappings()
        .all()
    )
    assert len(rows) == len({row["product_id"] for row in rows}) == 3
    table = {
        r["supplier_article"] if r["source_id"] == ids["source_id"] else "part": r for r in rows
    }
    expected = {COLD: prices[0], HOT: prices[1], "part": part_price}
    assert set(table) == set(expected)
    for code, row in table.items():
        assert row["currency"] == "USD"
        assert row["retail_price"] == row["listed_price"] == Decimal(expected[code])
        assert row["wholesale_price"] is None and row["price_unit"] is None
        terms = row["source_terms"]
        assert terms["cnp"] and terms["retail_only"] and terms["unconfirmed_price_unit"]
    assert table["part"]["source_terms"]["supplier_code"] == "00073"
    return table


async def _initial(c, conn, site):
    ids = await site.register(c.jobs, "Europe/Moscow")
    owner, main, child = ids["supplier_id"], ids["source_id"], ids["spares_id"]
    assert isinstance(ids["job_id"], UUID)
    assert await _queued(conn, main) == [ids["job_id"]]
    assert not await _queued(conn, child)
    rows = await c.catalog.source_list(owner)
    assert len(rows) == 2 and {s["code"] for s in rows} == {cnp.RETAIL, cnp.SPARES}
    assert all(s["enabled"] and s["adapter"] == "cnp" for s in rows)
    follower = await c.catalog.get_source(child)
    assert not follower["refresh_interval_hours"] and follower["next_refresh_at"] is None
    source = await c.catalog.get_source(main)
    assert source["refresh_interval_hours"] == 168 and source["refresh_time"] == "03:00"
    assert source["refresh_weekday"] == 5 and source["next_refresh_at"] == SATURDAY
    with pytest.raises(Conflict):
        await c.jobs.enqueue(child, "operator")
    assert await c.jobs.enqueue(main, "operator") == ids["job_id"]
    await _cycle(c, conn, ids, ids["job_id"])
    assert site.discovery == 1 and set(site.calls) == set(site.files)
    assert site.parsed == {NOV: 1, JAN: 1, "parts": 1}
    source = await c.catalog.get_source(main)
    assert source["config"]["cnp_pending"] == JAN
    assert source["next_refresh_at"] == SATURDAY
    status = source["config"]["cnp_status"]
    assert any(
        v["key"] == cnp.RETAIL and v["stamp"] == JAN and v["status"] == "pending" for v in status
    )
    assert any(v["key"] == cnp.SPARES and v["stamp"] == NOV for v in status)
    accepted = list(
        await conn.scalars(
            select(price_lists.c.price_date).where(price_lists.c.source_id.in_([main, child]))
        )
    )
    assert accepted == [date.fromisoformat(NOV)] * 2
    return ids


@pytest.mark.parametrize("delay", [timedelta(), timedelta(hours=5)])
async def test_two_series_replay_restart_activation_and_manual_race(db, site, delay):
    c, conn = db
    ids = await _initial(c, conn, site)
    main = ids["source_id"]
    first = await _current(conn, ids, site.tariffs[NOV])
    assert not (await site.register(c.jobs, "Europe/Moscow"))["job_id"]
    site.moment = SATURDAY
    await c.jobs.schedule_due()
    [scheduled] = await _queued(conn, main)
    assert await c.jobs.enqueue(main, "operator") == scheduled
    await c.jobs.schedule_due()
    await _cycle(c, conn, ids, scheduled)
    assert site.parsed == {NOV: 1, JAN: 1, "parts": 1}
    assert (await c.catalog.get_source(main))["next_refresh_at"] == SWITCH
    site.moment = SWITCH - timedelta(minutes=1)
    await c.jobs.schedule_due()
    assert not await _queued(conn, main)
    assert await _current(conn, ids, site.tariffs[NOV]) == first
    # Все условия активации должны восстановиться без состояния прежнего процесса.
    c = Container(c.settings)
    site.moment = SWITCH + delay
    await c.jobs.schedule_due()
    [scheduled] = await _queued(conn, main)
    await c.jobs.schedule_due()
    assert await c.jobs.enqueue(main, "operator") == scheduled
    await _cycle(c, conn, ids, scheduled)
    await c.jobs.schedule_due()
    assert not await _queued(conn, main)
    source = await c.catalog.get_source(main)
    assert not source["config"].get("cnp_pending")
    assert source["next_refresh_at"] == SATURDAY + timedelta(weeks=1)
    last = await _current(conn, ids, site.tariffs[JAN])
    assert first["part"] == last["part"]
    for key in (COLD, HOT):
        assert last[key]["id"] == first[key]["id"]
        assert last[key]["product_id"] == first[key]["product_id"]
        assert last[key]["current_version_id"] != first[key]["current_version_id"]
        history = await c.catalog.history(last[key]["id"])
        assert {v["retail_price"] for v in history} == {
            first[key]["retail_price"],
            last[key]["retail_price"],
        }
        assert len(history) == 2
    assert len(await c.catalog.snapshots(main)) == 2
    assert len(await c.catalog.snapshots(ids["spares_id"])) == 1
    assert site.discovery == 3


async def test_same_url_same_edition_correction_changes_one_series(db, site):
    c, conn = db
    ids = await _initial(c, conn, site)
    first = await _current(conn, ids, site.tariffs[NOV])
    site.moment += timedelta(days=1)
    site.files["parts.xlsx"] = site.xlsx([["Вал", 15]])
    site.part_price = "15"
    await _cycle(c, conn, ids, await c.jobs.enqueue(ids["source_id"], "operator"))
    last = await _current(conn, ids, site.tariffs[NOV], "15")
    assert first[COLD] == last[COLD] and first[HOT] == last[HOT]
    assert first["part"]["id"] == last["part"]["id"]
    assert first["part"]["current_version_id"] != last["part"]["current_version_id"]
    assert site.parsed == {NOV: 1, JAN: 1, "parts": 2}
    assert len(await c.catalog.snapshots(ids["spares_id"])) == 2


async def test_bad_equipment_never_publishes_first_half_or_blocks_spares(db, site):
    c, conn = db
    ids = await _initial(c, conn, site)
    first = await _current(conn, ids, site.tariffs[NOV])
    site.moment += timedelta(days=1)
    site.bad = NOV
    site.files["nov.xlsx"] = site.xlsx([["Изменение", 420]])
    site.tariffs[NOV] = ("420", "450")
    site.files["parts.xlsx"] = site.xlsx([["Вал", 18]])
    site.part_price = "18"
    ident = await c.jobs.enqueue(ids["source_id"], "operator")
    with patch.object(job_store, "now", lambda: datetime.now(UTC)):
        job, source = await c.jobs.claim(ident)
    try:
        await c.import_price.execute(job, source, c.jobs.progress)
    except SourceFormatError as exc:
        await c.import_store.finish(job, error=str(exc))
    [follow] = await _queued(conn, ids["spares_id"])
    await _consume(c, conn, follow)
    last = await _current(conn, ids, ("415", "435"), "18")
    assert first[COLD] == last[COLD] and first[HOT] == last[HOT]
    assert len(await c.catalog.snapshots(ids["source_id"])) == 1
    result = await c.jobs.get(ident)
    assert result["error"] or any(
        entry.get("reason") and entry["key"] == cnp.RETAIL
        for entry in result["progress"].get("series", [])
    )


async def test_withdrawn_january_is_not_published_from_cache(db, site):
    c, conn = db
    ids = await _initial(c, conn, site)
    first = await _current(conn, ids, site.tariffs[NOV])
    site.listing[cnp.RETAIL].pop(JAN)
    site.moment = SWITCH
    await c.jobs.schedule_due()
    [ident] = await _queued(conn, ids["source_id"])
    await _cycle(c, conn, ids, ident)
    assert site.discovery == 2
    assert await _current(conn, ids, site.tariffs[NOV]) == first
    assert len(await c.catalog.snapshots(ids["source_id"])) == 1


async def test_first_activation_after_deadline_never_publishes_superseded_prices(db, site):
    c, conn = db
    site.moment = SWITCH + timedelta(minutes=1)
    ids = await site.register(c.jobs, "Europe/Moscow")
    await _cycle(c, conn, ids, ids["job_id"])
    await _current(conn, ids, site.tariffs[JAN])
    [latest] = await c.catalog.snapshots(ids["source_id"])
    assert latest["is_current"] and latest["price_date"] == date.fromisoformat(JAN)
    source = await c.catalog.get_source(ids["source_id"])
    assert not source["config"].get("cnp_pending")
    assert source["next_refresh_at"] == SATURDAY + timedelta(weeks=1)


async def test_existing_supplier_retains_contacts_and_disabled_calendar(db, site):
    c, conn = db
    owner, guid = uuid4(), uuid4()
    await conn.execute(
        insert(suppliers).values(
            id=owner,
            name="Местная карточка",
            slug="local-cnp",
            inn=cnp.INN,
            kpp=cnp.KPP,
            onec_guid=guid,
            notes="Для снабжения",
            phone="123",
        )
    )
    ids = await _initial(c, conn, site)
    assert ids["supplier_id"] == owner
    main = ids["source_id"]
    change = await c.connections.prepare(
        await c.catalog.get_source(main), {"refresh_interval_hours": 0}
    )
    await c.catalog.change_source(change, "operator", supplier_id=owner)
    again = await site.register(c.jobs, "Europe/Moscow")
    assert (
        not again["job_id"]
        and again["source_id"] == main
        and again["spares_id"] == ids["spares_id"]
    )
    seller = (await conn.execute(select(suppliers).where(suppliers.c.id == owner))).mappings().one()
    assert (
        seller["onec_guid"] == guid
        and seller["notes"] == "Для снабжения"
        and seller["phone"] == "123"
    )
    assert not (await c.catalog.get_source(main))["refresh_interval_hours"]
    assert len(await c.catalog.source_list(owner)) == 2


@pytest.mark.parametrize("archived", [True, False])
async def test_archive_or_other_branch_blocks_registration(db, site, archived):
    c, conn = db
    await conn.execute(
        insert(suppliers).values(
            id=uuid4(),
            name="CNP Russia",
            slug="cnp-test",
            inn=cnp.INN,
            kpp=cnp.KPP if archived else "771403333",
            archived_at=FIRST if archived else None,
        )
    )
    with pytest.raises(Conflict):
        await site.register(c.jobs, "Europe/Moscow")
    assert (
        await conn.scalar(
            select(func.count()).select_from(suppliers).where(suppliers.c.inn == cnp.INN)
        )
        == 1
    )
    assert site.discovery == 0


async def test_unrelated_source_and_links_are_not_reassigned(db, site):
    c, conn = db
    owner, previous = uuid4(), uuid4()
    await conn.execute(
        insert(suppliers).values(
            id=owner, name="Дилер CNP", slug="dealer-cnp", inn="7700123450", kpp="770001001"
        )
    )
    await conn.execute(
        insert(sources).values(
            id=previous,
            supplier_id=owner,
            code="dealer",
            name="Прайс дилера CNP",
            adapter="generic",
            kind="xlsx",
            enabled=False,
            full_catalog=False,
        )
    )
    ids = await site.register(c.jobs, "Europe/Moscow")
    assert ids["supplier_id"] != owner
    assert await conn.scalar(select(sources.c.supplier_id).where(sources.c.id == previous)) == owner
    assert len(await c.catalog.source_list(ids["supplier_id"])) == 2
