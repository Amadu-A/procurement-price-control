# tests/test_cbr_rates.py
"""Курсы в каталоге, спецификациях и закупке, конкурентное заполнение и откат."""

import asyncio
import importlib
import os
from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from lxml import html
from sqlalchemy import text, update

from app.application.source_ports import SourceFormatError
from app.domain import currency
from app.domain.pricing import estimate
from app.domain.specification_prices import PriceUnavailable, price_offer
from app.infrastructure.database import currencies as fx
from app.infrastructure.database.catalog import Catalog, CurrentPrices, price_options
from app.infrastructure.database.connection import database
from app.infrastructure.database.schema import currency_sync as sync
from app.infrastructure.sources import cbr_rates as cbr
from app.infrastructure.sources import http
from app.presentation import web
from tests.test_adl_pricing import _BASE, _OFFER
from tests.test_gazovik_payment import madas
from tests.test_specification_pricing import offer, priced, query

DAY = date(2026, 12, 25)
CTX = dict(comparison_currency="RUB", date=DAY, tax_comparison_mode="estimate")
URL = "https://www.cbr.ru/"
XML = b"""<ValCurs Date="25.12.2026">
<Valute><CharCode>USD</CharCode><Nominal>100</Nominal><Value>9000,00</Value></Valute>
<Valute><CharCode>EUR</CharCode><Nominal>1</Nominal><Value>90,00</Value></Valute>
</ValCurs>"""


def snap(usd="90.00", eur="90.00", day=DAY):
    return dict(
        day=str(day),
        rates={
            k: dict(unit=v, effective=str(DAY), url=URL)
            for k, v in (("USD", usd), ("EUR", eur))
            if v
        },
    )


def pump(**changes):
    return offer(
        **dict(
            dict(
                supplier_inn="5047257410",
                series="kipa_equipment",
                parser_profile="kipa_xlsx",
                source_terms=dict(single_gross_price=True),
                price_status="numeric",
                retail_price=None,
                listed_price=Decimal(1780),
                price_with_vat=Decimal(1780),
                price_without_vat=None,
                product_unit="шт.",
                currency="USD",
                cbr_rate=snap(),
                supplier_article=None,
                purchase_price_field="listed_price",
            ),
            **changes,
        )
    )


@pytest.mark.parametrize("published,expected", [(None, "Не указана"), (DAY, "25.12.2026")])
def test_drawer_keeps_publication_separate_from_observation(published, expected):
    row = currency.evaluate(
        pump(price_date=published, catalog_seen=DAY - timedelta(days=1)), DAY, snap()
    )
    [quote] = price_options(row)
    item = dict(
        row,
        id="item",
        source_kind="xlsx",
        terms_source_terms=row["source_terms"],
        terms_available_quantity=None,
        terms_vat_rate=None,
        terms_lead_time_days=None,
        terms_pack_quantity=None,
        quote=quote,
        prices=[quote],
    )
    body = web.templates.get_template("product_drawer.html").render(
        detail=dict(id="id", name="Контрольный товар", attributes={}),
        supplier_groups=[dict(name="Контроль", offers=[item], history=[])],
        articles=[],
        operator=False,
    )
    drawer = html.fromstring(body)
    assert drawer.xpath("//dt[.='Дата прайса']/following-sibling::dd/text()") == [expected]
    assert drawer.xpath("//dt[.='Дата оценки']/following-sibling::dd/text()") == ["25.12.2026"]


def test_xml_and_independent_codes():
    data = cbr.parse(XML, DAY + timedelta(days=2), URL)
    assert data.effective == DAY and data.quotes["USD"] == cbr.Quote(
        100, Decimal(9000), Decimal(90)
    )
    assert cbr.parse(XML.replace(b"USD", b"JPY"), DAY, URL, ("JPY",)).quotes["JPY"].unit == 90
    for value in (b"0", b"NaN", b"-1", b"1,2.4"):
        assert set(cbr.parse(XML.replace(b"9000,00", value), DAY, URL).quotes) == {"EUR"}
    assert set(cbr.parse(XML.replace(b"USD", b"RUB"), DAY, URL).quotes) == {"EUR"}
    repeated = XML.replace(b"</ValCurs>", b"<Valute><CharCode>USD</CharCode></Valute></ValCurs>")
    assert set(cbr.parse(repeated, DAY, URL).quotes) == {"EUR"}


@pytest.mark.parametrize(
    "body",
    [
        b"?",
        b"<!DOCTYPE x>" + XML,
        XML[:-4],
        XML.replace(b"25.", b"26."),
        XML.replace(b"25.", b"32."),
    ],
)
def test_bad_bulletin(body):
    with pytest.raises(SourceFormatError):
        cbr.parse(body, DAY, URL)


@pytest.mark.parametrize("series,profile", list(currency.KIPA.items()))
async def test_catalog_and_all_prices(series, profile):
    original = pump(series=series, parser_profile=profile)
    batch = CurrentPrices(None, snap())
    row = await batch.current(original)
    [view] = price_options(row)
    assert view["amount"] == 160200 and view["currency"] == "RUB" and "с НДС" in view["label"]
    other = dict(
        row,
        supplier_id="other",
        currency="RUB",
        source_terms={},
        price_with_vat=Decimal(9000),
        listed_price=Decimal(9000),
    )
    assert Catalog.display_price({}, [row, other])["price_from"] == 9000
    assert (await batch.current(row)) == row
    result = price_offer(query("Насос"), row, [], CTX)
    assert (result["purchase_price"], result["total"]) == ("160200.00", "320400.00")
    assert (
        result["price_date"] is None and result["vat_rate"] is None and not result["order_allowed"]
    )
    assert result["valuation"]["coefficient"] == "1.00"
    assert result["valuation"]["original"] == "1780.00"
    assert (
        estimate(
            Decimal(2),
            "шт.",
            row,
            {**CTX, "rates": {"USD": {"value": 75}, "RUB": {"value": 3}}},
            [],
        )["goods_comparison"]
        == 320400
    )
    assert (
        price_offer(query("Насос"), original, [], dict(CTX, comparison_currency="USD"))["total"]
        == "3560.00"
    )
    with pytest.raises(PriceUnavailable):
        price_offer(query("Насос"), row, [], dict(CTX, tax_comparison_mode="without_vat"))
    assert (
        priced([original, offer(supplier_id="other", offer_id="other")], date=DAY)["supplier_id"]
        == "other"
    )
    changed = await CurrentPrices(None, snap("91", day=DAY + timedelta(days=1))).current(original)
    assert changed["price_with_vat"] == 161980 and original["listed_price"] == 1780
    assert (await batch.current(original))["price_with_vat"] == 160200


def test_same_document_three_rules_and_independent_failure():
    adl = dict(_OFFER, source_terms=dict(adl=True, base=dict(_BASE, net="100"), rate=snap()))
    assert price_offer(query("Кран"), adl, [], CTX)["purchase_price"] == "9450.00"
    assert (
        price_offer(query("Кран"), madas(cbr_rate=snap()), [], CTX)["purchase_price"] == "278460.00"
    )
    diff = snap(eur="95.00")
    assert (
        price_offer(query("Кран"), madas(cbr_rate=diff), [], CTX)["purchase_price"] == "293930.00"
    )
    assert (
        price_offer(query("Насос"), pump(cbr_rate=diff), [], CTX)["purchase_price"] == "160200.00"
    )
    with pytest.raises(PriceUnavailable, match="курса USD"):
        price_offer(query("Насос"), pump(cbr_rate=snap(None)), [], CTX)
    assert (
        priced([pump(cbr_rate=snap(None)), offer(supplier_id="b", offer_id="b")], date=DAY)[
            "supplier_id"
        ]
        == "b"
    )
    for row in (pump(supplier_inn="x"), pump(parser_profile="x")):
        other = currency.evaluate(row, DAY, snap())
        assert other["currency"] == "RUB"
        assert other["source_terms"]["valuation"]["rule"] == "cbr"
    for row in (
        pump(price_status="invalid"),
        pump(vat_mode="excluded"),
        pump(listed_price=0),
    ):
        assert currency.evaluate(row, DAY, snap())["currency"] == "USD"


@pytest.fixture
async def pg(settings):
    port = os.getenv("PPC_TEST_POSTGRES_PORT")
    if not port:
        pytest.skip("Нужна изолированная БД")
    settings.postgres_port = int(port)
    assert settings.postgres_host == "127.0.0.1" and settings.postgres_user == "procurement_quality"
    assert settings.postgres_db.startswith("procurement_quality")
    engine = database(settings)
    try:
        yield engine
    finally:
        await engine.dispose()


async def test_upgrade_roundtrip(pg):
    migration = importlib.import_module("migrations.versions.0026_cbr_rates")

    def run(conn, action):
        with Operations.context(MigrationContext.configure(conn)):
            action()

    async with pg.connect() as conn:
        await conn.run_sync(run, migration.downgrade)
        await conn.execute(
            text("""INSERT INTO adl_eur_rates(day,rate)
        SELECT '2026-12-25',jsonb_build_object('eur','90.00','day','2026-12-25','effective','2026-12-25','url','https://www.cbr.ru/')""")
        )
        old = (await conn.execute(text("select * from adl_eur_rates order by day"))).all()
        await conn.run_sync(run, migration.upgrade)
        assert (await fx.rate_for(conn, DAY))["rates"]["EUR"]["nominal"] is None
        await fx._store(
            conn, DAY, cbr.parse(XML, DAY, URL), await conn.scalar(text("select now()"))
        )
        for _ in range(2):
            await conn.run_sync(run, migration.downgrade)
            assert (
                old == (await conn.execute(text("select * from adl_eur_rates order by day"))).all()
            )
            await conn.run_sync(run, migration.upgrade)
            values = (await fx.rate_for(conn, DAY))["rates"]
            assert values["EUR"]["nominal"] == 1 and values["USD"]["unit"] == "90.00"
        await conn.rollback()


async def test_workers_recovery_midnight_and_history(pg, monkeypatch):
    days = [DAY]
    calls = []
    body = [XML]

    def send(request):
        calls.append(request.url.params["date_req"])
        return httpx.Response(200, content=body[0])

    monkeypatch.setattr(http, "PinnedTransport", lambda: httpx.MockTransport(send))
    monkeypatch.setattr(fx, "today", lambda: days[0])

    async def due():
        async with pg.begin() as conn:
            await conn.execute(
                update(sync).where(sync.c.day == days[0]).values(retry_at=text("now()"))
            )

    async with pg.connect() as conn:
        assert not await conn.scalar(text("select count(*) from currency_rates"))
    try:
        await asyncio.gather(*(fx.synchronize(pg, 3) for _ in range(4)))
        await pg.dispose()
        await fx.synchronize(pg, 3)
        assert calls == ["25/12/2026"]
        days[0] += timedelta(days=1)
        body[0] = XML.replace(b"USD", b"XXX")
        assert await fx.synchronize(pg, 3) == ["USD"]
        assert await fx.synchronize(pg, 3) == ["USD"] and len(calls) == 2
        await due()
        body[0] = b"invalid"
        assert await fx.synchronize(pg, 3) == ["USD"]
        assert (await fx.status(pg, days[0]))["sync"]["attempts"] == 2
        await due()
        body[0] = XML.replace(b"9000", b"9100")
        assert await fx.synchronize(pg, 3) == []
        async with pg.connect() as conn:
            snapshot = await fx.rate_for(conn, days[0])
            assert currency.evaluate(pump(), days[0], snapshot)["listed_price"] == 161980
            assert snapshot["rates"]["EUR"]["effective"] == str(DAY)
        await fx.synchronize(pg, 3)
        assert calls.count("26/12/2026") == 3
        older = DAY - timedelta(days=1)
        await fx.status(pg, older, request=True)
        assert len(calls) == 4
        body[0] = XML.replace(b"25.", b"24.")
        await fx.synchronize(pg, 3)
        assert calls[-1] == "24/12/2026" and not (await fx.status(pg, older))["missing"]
    finally:
        async with pg.begin() as conn:
            for table in ("currency_rates", "currency_sync"):
                await conn.execute(
                    text(f"delete from {table} where day between '2026-12-24' and '2026-12-26'")
                )


async def test_expand_previous_download_without_network(pg, monkeypatch):
    async with pg.begin() as conn:
        old = cbr.parse(XML, DAY, URL)
        await fx._store(conn, DAY, old, await conn.scalar(text("select now()")))
        data = cbr.parse(
            XML.replace(
                b"</ValCurs>",
                b"<Valute><CharCode>TRY</CharCode><Nominal>10</Nominal><Value>22,50</Value></Valute></ValCurs>",
            ),
            DAY,
            URL,
        )
        await conn.execute(
            sync.insert().values(
                day=DAY,
                attempts=1,
                digest=data.digest,
                bulletin=data.xml,
                checked_at=text("now()"),
                retry_at=None,
            )
        )

    def deny(*args):
        raise AssertionError("Повторная загрузка справочника")

    monkeypatch.setattr(cbr, "fetch", deny)
    monkeypatch.setattr(fx, "today", lambda: DAY)
    try:
        for _ in range(2):
            await fx.synchronize(pg, 3)
            status = await fx.status(pg, DAY)
            assert status["snapshot"]["rates"]["TRY"]["unit"] == "2.25"
            assert status["sync"]["attempts"] == 1
    finally:
        async with pg.begin() as conn:
            for table in ("currency_rates", "currency_sync"):
                await conn.execute(text(f"delete from {table} where day='2026-12-25'"))
