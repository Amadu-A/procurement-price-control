# tests/test_metallservis_cycle.py
"""Смена редакций общего архива в изолированной PostgreSQL, без внешнего сайта и VLM."""

import json
import os
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

import pytest
from sqlalchemy import select

from app.application.source_ports import SourceFormatError
from app.composition.container import Container
from app.infrastructure.database import jobs as job_store
from app.infrastructure.database import metallservis_registration as registration
from app.infrastructure.database.enrichment_inputs import next_products
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.schema import offers, price_lists, versions
from app.infrastructure.sources import http
from app.infrastructure.sources.metallservis import books, publication
from tests.test_cnp_cycle import _consume, _queued
from tests.test_fiztech_postgres import db as db
from tests.test_metallservis_books import _Sheet

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"),
    reason="Нужна отдельная PostgreSQL procurement_quality с применёнными миграциями",
)

_TODAY = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
_START = _TODAY + timedelta(days=(2 - _TODAY.weekday()) % 7 + 7)
_SATURDAY = (_START + timedelta(days=3)).replace(hour=4)
_OLE = bytes.fromhex("D0CF11E0A1B11AE1")
_PAGE = """<div class="pagePrice">
<div class="PriceHeader">Москва 28.12.2026 цены с учётом НДС</div>
<ul class="pagePriceList"><li><a href="/prices/metserv.zip?v=2" download>ZIP</a>
Общий прайс по фирме</li></ul></div>""".encode()

# Каталог, группа, две подписи местной шапки, исполнение, единица. Цены синтетические.
_SHEET = "listovojprokat"
_PROFILES = {
    _SHEET: ("Листовой прокат", "СТАЛЬ ЛИСТОВАЯ Г/К ОБЫЧ КАЧЕСТВА", "Марка", "толщина", "Ст3", "т"),
    "kachestvst": ("Качественный прокат", "СТАЛЬ СОРТ КОНСТР КРУГ", "Марка", "диаметр", "Ст3", "т"),
    "cvetmet": ("Цветной прокат", "АЛЮМИНИЕВЫЙ КРУГ", "", "диаметр", "АД1", "т"),
    "engineering": (
        "Инженерные системы",
        "Фланцы стальные",
        "Наименование",
        "диаметр",
        "Фланец стальной воротниковый Ду воротниковый, сталь Py16",
        "шт",
    ),
    "krepezh": (
        "Крепеж",
        "Анкерная техника",
        "Наим.,Диаметр",
        "длина",
        "Анкер забивной 10",
        "тыс.шт",
    ),
    "metizy": ("Метизы метсырьё", "СТАЛЬ СОРТ Х/Т КАЛИБРОВКА КРУГ", "Марка", "диаметр", "40Х", "т"),
    "nerzhaveika": (
        "Нержавейка",
        "СТАЛЬ ЛИСТОВАЯ НЕРЖАВ НИКЕЛЕСОД",
        "Марка",
        "толщина",
        "г/к н/с 08Х18Н10",
        "т",
    ),
    "profnastil": (
        "Профнастил",
        "ПРОФНАСТИЛ ОКРАШЕННЫЙ",
        "Наименование",
        "толщина",
        "Н75 750",
        "м",
    ),
    "sortovojprokat": (
        "Сортовой прокат (цена от 5 т.)",
        "АРМАТУРА",
        "Марка",
        "диаметр",
        "кл А1 А240",
        "т",
    ),
    "truby": (
        "Трубы",
        "ТРУБЫ ВОДОГАЗОПРОВ. ЧЕРНЫЕ ГОСТ 3262-75",
        "Диаметр",
        "стенка",
        "ДУ 15 черн",
        "теор.т",
    ),
}


def _book(filename, data, *, settings=None):
    """Подменяем декодирование BIFF. Разбор шапок, вариантов и тарифов штатный."""
    key, entries = json.loads(data[len(_OLE) :])
    catalog, group, first, second, primary, unit = _PROFILES[key]
    sheet = _Sheet()
    sheet.horizontal_page_breaks = []
    sheet.merged_cells = [(4, 5, 0, 4)]
    sheet.nrows = 6 + len(entries)
    sheet.rows = [[""] * sheet.ncols for _ in range(sheet.nrows)]
    sheet.rows[2][5] = "Прайс-лист от 28.12.2026 11:03"
    sheet.rows[3][0] = catalog
    sheet.rows[4][0] = group
    sheet.rows[5][:4] = [first, second, "Ед. изм.", "Цена"]
    for i, (variant, price) in enumerate(entries, 6):
        sheet.rows[i][:4] = [primary, variant, unit, price]
    return books._parse(sheet, settings)


class Site:
    def __init__(self):
        self.moment = _START
        self.calls = Counter()
        self.comment = b""
        self.defect = None
        self.entries = {key: [("10", "120")] for key in _PROFILES}
        self.sizes = [(str(i), "100") for i in range(4, 44)]
        self.entries[_SHEET] = self.sizes

    def archive(self):
        stream = BytesIO()
        with ZipFile(stream, "w") as archive:
            archive.comment = self.comment
            for key, entries in self.entries.items():
                if self.defect == "missing" and key == "truby":
                    continue
                body = _OLE + json.dumps([key, entries]).encode()
                archive.writestr(ZipInfo(key + ".xls"), body)
        data = stream.getvalue()
        if self.defect == "crc":
            return data.replace(_OLE, bytes(len(_OLE)), 1)
        return data

    def fetch(self, client, url, *, page):
        client.requests += 1
        self.calls["page" if page else "zip"] += 1
        data = _PAGE if page else self.archive()
        return data, dict(
            url=url,
            final_url=url,
            received_at=self.moment.isoformat(),
            http_status=200,
            etag=None,
            last_modified=None,
            sha256=sha256(data).hexdigest(),
            size=len(data),
        )


@pytest.fixture
def site(monkeypatch):
    from app.infrastructure.database import metallservis_import
    from app.infrastructure.sources.metallservis import edition

    site = Site()
    for module in (job_store, registration, metallservis_import):
        monkeypatch.setattr(module, "now", lambda: site.moment, raising=False)
    monkeypatch.setattr(http, "PinnedTransport", lambda: pytest.fail("Запрос к поставщику"))
    monkeypatch.setattr(
        publication._Client, "_get", lambda client, url, *, page: site.fetch(client, url, page=page)
    )
    monkeypatch.setattr(edition, "parse_book", _book)
    return site


async def _start(c, conn):
    ids = await registration.register(c.jobs, "Europe/Moscow")
    sid = ids["source_id"]
    assert await c.jobs.enqueue(sid, "operator") == ids["job_id"]
    with pytest.raises(Conflict):
        await c.jobs.enqueue(sid, "operator", idempotency_key="spec-test")
    assert await _queued(conn, sid) == [ids["job_id"]]
    await _consume(c, conn, ids["job_id"])
    assert not (await registration.register(c.jobs, "Europe/Moscow"))["job_id"]
    assert not await _queued(conn, sid)
    source = await c.catalog.get_source(sid)
    assert source["next_refresh_at"] == _SATURDAY
    assert {s["filename"] for s in source["config"]["metallservis_status"]} == {
        key + ".xls" for key in _PROFILES
    }
    assert not await next_products(conn, None, 1, ids["supplier_id"])
    return sid


async def _refresh(c, conn, sid, site):
    site.moment += timedelta(minutes=10)
    await _consume(c, conn, await c.jobs.enqueue(sid, "operator"))
    return await _active(conn, sid)


async def _active(conn, sid):
    stmt = (
        select(
            offers.c.id,
            offers.c.product_id,
            offers.c.current_version_id,
            offers.c.original_name,
            offers.c.original_brand,
            offers.c.supplier_article,
            offers.c.mpn_raw,
            versions.c.currency,
            versions.c.vat_mode,
            versions.c.vat_rate,
            versions.c.price_unit,
            versions.c.price_quantity,
            versions.c.pack_quantity,
            versions.c.listed_price,
            versions.c.source_terms,
        )
        .select_from(offers.join(versions, versions.c.id == offers.c.current_version_id))
        .where(offers.c.source_id == sid, offers.c.is_available_in_source)
    )
    sizes = {}
    rows = (await conn.execute(stmt)).mappings().all()
    for row in rows:
        terms = row["source_terms"]
        assert terms["metallservis"] and not row["supplier_article"] and not row["mpn_raw"]
        assert not row["original_brand"]
        assert row["currency"] == "RUB" and row["vat_mode"] == "included"
        assert row["vat_rate"] is None
        if terms["unit"] == "тыс.шт":
            assert row["price_unit"] == "шт" and row["price_quantity"] == 1000
            assert row["pack_quantity"] is None
        if terms["unit"] == "теор.т":
            assert row["price_unit"] == "теор.т"
        if row["original_name"].startswith(_PROFILES[_SHEET][1]):
            size = terms["variant"]
            assert terms["unit"] == "т" and size not in sizes
            sizes[size] = row
    assert len(sizes) == len(rows) - len(_PROFILES) + 1
    assert len({r["product_id"] for r in sizes.values()}) == len(sizes)
    return sizes


async def _current(conn, sid):
    query = select(price_lists.c.id).where(price_lists.c.source_id == sid, price_lists.c.is_current)
    return (await conn.execute(query)).scalar_one()


async def test_manual_scheduled_identical_repacked_and_reordered(db, site):
    c, conn = db
    sid = await _start(c, conn)
    before = await _active(conn, sid)
    assert len(before) == 40 and before["4"]["listed_price"] == 100
    assert await _refresh(c, conn, sid, site) == before
    site.comment = b"repacked"
    assert await _refresh(c, conn, sid, site) == before
    c = Container(c.settings)
    site.sizes.reverse()
    site.moment = _SATURDAY
    await c.jobs.schedule_due()
    [scheduled] = await _queued(conn, sid)
    assert await c.jobs.enqueue(sid, "operator") == scheduled
    await c.jobs.schedule_due()
    await _consume(c, conn, scheduled)
    assert not await _queued(conn, sid)
    assert (await c.catalog.get_source(sid))["next_refresh_at"] == _SATURDAY + timedelta(days=7)
    assert site.calls == {"page": 4, "zip": 4}
    after = await _active(conn, sid)
    for size, old in before.items():
        assert after[size]["current_version_id"] == old["current_version_id"]
    assert len(await c.catalog.history(before["4"]["id"])) == 1


async def test_price_zero_withdrawal_and_return_preserve_identity(db, site):
    c, conn = db
    sid = await _start(c, conn)
    before = await _active(conn, sid)
    site.sizes[:3] = [("4", "125"), ("5", "0"), ("71", "100")]
    changed = await _refresh(c, conn, sid, site)
    assert set(changed) == (set(before) - {"6"}) | {"71"}
    assert changed["5"]["listed_price"] is None and not changed["5"]["source_terms"]["prices"]
    assert changed["4"]["listed_price"] == 125
    for size in ("4", "5"):
        assert changed[size]["id"] == before[size]["id"]
        assert changed[size]["product_id"] == before[size]["product_id"]
    assert {v["listed_price"] for v in await c.catalog.history(before["4"]["id"])} == {100, 125}
    site.sizes[2] = ("6", "100")
    returned = await _refresh(c, conn, sid, site)
    assert set(returned) == set(before)
    assert returned["6"]["id"] == before["6"]["id"]
    assert returned["6"]["product_id"] == before["6"]["product_id"]


async def test_tariff_set_and_repeated_size_not_positional(db, site):
    c, conn = db
    site.sizes.extend([("4", "120"), ("4", "130"), ("4", "120")])
    sid = await _start(c, conn)
    before = (await _active(conn, sid))["4"]
    assert before["listed_price"] is None
    assert sorted(map(Decimal, before["source_terms"]["prices"])) == [100, 120, 130]
    [original] = await c.catalog._offers(conn, before["product_id"])
    rates = {Decimal(r["amount"]): r["basis"] for r in original["prices"]}
    assert set(rates) == {100, 120, 130}
    assert "D47" in rates[120] and "D49" in rates[120]
    site.sizes[-3:] = [("4", "130"), ("4", "120"), ("4", "120")]
    reordered = (await _refresh(c, conn, sid, site))["4"]
    assert reordered["current_version_id"] == before["current_version_id"]
    [current] = await c.catalog._offers(conn, before["product_id"])
    rates = {Decimal(r["amount"]): r["basis"] for r in current["prices"]}
    assert "D48" in rates[120] and "D49" in rates[120] and "D47" in rates[130]
    site.sizes.pop(-3)
    changed = (await _refresh(c, conn, sid, site))["4"]
    assert changed["id"] == before["id"] and changed["listed_price"] is None
    assert sorted(map(Decimal, changed["source_terms"]["prices"])) == [100, 120]
    del site.sizes[-2:]
    unique = (await _refresh(c, conn, sid, site))["4"]
    assert unique["id"] == before["id"] and unique["listed_price"] == 100
    assert list(map(Decimal, unique["source_terms"]["prices"])) == [100]
    site.sizes.extend([("4", "120"), ("4", "130")])
    returned = (await _refresh(c, conn, sid, site))["4"]
    assert returned["id"] == before["id"]
    assert sorted(map(Decimal, returned["source_terms"]["prices"])) == [100, 120, 130]


@pytest.mark.parametrize("defect", ["missing", "crc", "malformed"])
async def test_damaged_publication_cannot_switch_any_book(db, site, defect):
    c, conn = db
    sid = await _start(c, conn)
    original, before = await _current(conn, sid), await _active(conn, sid)
    site.sizes[0] = ("4", "999")
    site.defect = defect
    if defect == "malformed":
        site.entries["truby"] = [("10", "повреждено")]
    site.moment += timedelta(minutes=10)
    ident = await c.jobs.enqueue(sid, "operator")
    with patch.object(job_store, "now", lambda: datetime.now(UTC)):
        job, source = await c.jobs.claim(ident)
    with pytest.raises(SourceFormatError) as error:
        await c.import_price.execute(job, source, c.jobs.progress)
    await c.import_store.finish(job, error=str(error.value))
    assert (await c.jobs.get(ident))["status"] == "failed"
    assert (await c.catalog.get_source(sid))["last_error"]
    assert await _current(conn, sid) == original
    assert await _active(conn, sid) == before


async def test_restore_previous_archive_without_network(db, site):
    from app.infrastructure.database.metallservis_import import restore

    c, conn = db
    sid = await _start(c, conn)
    original, before = await _current(conn, sid), await _active(conn, sid)
    site.sizes[0] = ("4", "157")
    changed = await _refresh(c, conn, sid, site)
    assert changed["4"]["listed_price"] == 157
    site.moment += timedelta(minutes=10)
    await restore(c.jobs, original)
    [queued] = await _queued(conn, sid)
    await _consume(c, conn, queued)
    old = (await _active(conn, sid))["4"]
    assert old["id"] == before["4"]["id"] and old["listed_price"] == 100
    assert old["product_id"] == before["4"]["product_id"]
    assert site.calls == {"page": 2, "zip": 2}
