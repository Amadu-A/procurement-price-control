# tests/test_diagnose_petrovich.py
"""Публичные JSON коннектора, остановка при отказе и продолжение из очереди без сети."""

import json
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.infrastructure.database.schema import offers, versions
from app.infrastructure.sources import petrovich as p
from app.infrastructure.sources import petrovich_host as host
from app.infrastructure.sources import petrovich_json as data
from app.infrastructure.sources import petrovich_mcp as mcp
from scripts import check_petrovich_moscow as diag
from tests.test_postgres import consume, flow  # noqa: F401


def sample(ident="603758"):
    product = dict(
        code=int(ident),
        title="Тестовая труба " + ident,
        unit_title="шт",
        city_code="msk",
        price={"retail": 502, "gold": 400, "previous_price_retail": 604},
        price_alt={"retail": 32},
        is_can_buy=True,
        properties=[
            dict(title="Материал", value=[{"title": "Сталь"}]),
            dict(title="Длина", value=["5", "5"], unit="м"),
            dict(title="Длина", value="3", unit="м"),
            dict(title="Бренд", value="Насос"),
            dict(title="Модель", value="М10"),
        ],
        breadcrumbs=[dict(code=12106, title="Трубы", product_qty=0), dict(code=0, title="Профиль")],
    )
    result = dict(
        meta=dict(source="petrovich_card", cached=False),
        product_id=ident,
        brand="Насос",
        mpn="М10",
        title=product["title"],
        unit="шт",
        url=p.MOSCOW + f"product/{ident}/",
        price_rub=502,
        card_price_rub=400,
        alt_unit_price_rub=32,
        old_price_rub=604,
        in_stock=True,
        supply_days=2,
        supply_on_order=False,
        category_path=["Трубы", "Профиль"],
        specs=[
            dict(label=k, value=v)
            for k, v in [
                ("Материал", "Сталь"),
                ("Длина", "5, 5 м"),
                ("Длина", "3 м"),
                ("Бренд", "Насос"),
                ("Модель", "М10"),
            ]
        ],
    )
    return dict(state={"code": 20001}, data={"product": product}), result


def parse(body, result, ident="603758"):
    return p.verified(data.card(body, result, ident, lambda t: str(t or "")), ident, "Москва")


def test_confirmed_price_and_all_specs():
    body, result = sample()
    item = parse(body, result)
    assert item["retail"] == "502.00" and item["unit"] == "шт."
    assert item["category"] == "12106" and item["category_path"][-1] == "Профиль"
    assert item["specs"] == result["specs"]
    assert [(x["value"], x["unit"]) for x in item["param"] if x["name"] == "Длина"] == [
        ("5", "м"),
        ("5", "м"),
        ("3", "м"),
    ]
    row = p.row(item, 1, dict(price_region="Москва"))
    assert not any(
        key in json.dumps(row) for key in ("gold", "card_price", "price_alt", "old_price")
    )
    v = row["values"]
    assert (
        v["mpn"] is None and v["article"] is None and v["model"] == "М10" and v["sku"] == "603758"
    )
    assert v["retail_price"] == v["listed_price"] == "502.00"
    assert v["currency"] == "RUB" and v["vat_mode"] == "unknown"
    assert v["unit"] == v["price_unit"] == "шт."


@pytest.mark.parametrize("price", [None, 0, "0.00", ""])
def test_missing_retail_preserves_identity(price):
    body, result = sample()
    body["data"]["product"]["price"]["retail"] = price
    result.update(price_rub=None)
    item = parse(body, result)
    assert item["retail"] is None and item["code"] == result["product_id"] and item["param"]


def test_unavailable_never_substitutes_another_price():
    body, result = sample()
    raw = body["data"]["product"]
    raw.update(is_can_buy=False, properties=[])
    result.update(in_stock=False, price_rub=None, specs=[], brand="", mpn="")
    item = parse(body, result)
    assert item["retail"] is None and item["param"] == [] and item["availability"] is False


@pytest.mark.parametrize(
    "area,key,bad",
    [
        ("product", "price", {"retail": "?"}),
        ("product", "price", {"retail": -20}),
        ("product", "unit_title", "м"),
        ("product", "code", 603759),
        ("product", "city_code", "spb"),
        ("product", "currency", "USD"),
        ("product", "properties", None),
        ("product", "properties", [{"title": "Ширина", "value": [{}]}]),
        ("result", "specs", []),
        ("result", "price_rub", 400),
        ("result", "product_id", "4"),
        ("result", "url", "https://petrovich.ru/product/603758/"),
        ("state", "code", 40101),
        ("meta", "cached", True),
        ("meta", "source", "petrovich_search"),
    ],
)
def test_corrupt_rows_are_isolated(area, key, bad):
    body, result = sample()
    part = dict(
        product=body["data"]["product"], result=result, state=body["state"], meta=result["meta"]
    )
    part[area][key] = bad
    with pytest.raises(p.SourceFormatError):
        parse(body, result)


def test_overflow_and_confirmed_mpn():
    body, result = sample()
    raw = body["data"]["product"]
    raw["properties"].append(dict(title="Артикул", slug="artikul", value="P-52"))
    result.update(mpn="P-52")
    result["specs"].append(dict(label="Артикул", value="P-52"))
    for number in range(80):
        raw["properties"].append(dict(title="Метка", value=str(number)))
        if len(result["specs"]) < 80:
            result["specs"].append(dict(label="Метка", value=str(number)))
    item = parse(body, result)
    assert item["mpn"] == item["article"] == "P-52" and item["extra_specs"] == 6
    assert len(item["param"]) == 87 and item["param"][-1]["value"] == "79"


@pytest.mark.parametrize(
    "url",
    [
        "https://api.petrovich.ru/catalog/v5/products/603758?client_id=pet_site&city_code=spb",
        "https://api.petrovich.ru/catalog/v5/products/1?client_id=pet_site&city_code=msk",
        "https://127.0.0.1/catalog/v5/products/603758?client_id=pet_site&city_code=msk",
        "https://api.petrovich.ru/catalog/v5/products/603758?client_id=pet_site&city_code=msk&city_code=spb",
    ],
)
def test_reject_foreign_transport(url):
    with pytest.raises(p.Stop):
        mcp.validate_url(url, "603758")


@pytest.mark.parametrize("status", [401, 403, 406, 429])
async def test_refusal_prevents_retry_and_fallback(status, monkeypatch):
    async def reject(**params):
        raise p.Stop("Остановлено", status, temporary=True)

    page = SimpleNamespace(request=AsyncMock(side_effect=reject))
    with pytest.raises(p.Stop):
        await p.Crawl(p.Network(30), "Москва", AsyncMock(), before=AsyncMock()).run([page], [], {})
    page.request.assert_awaited_once_with(action="search")


async def test_denial_persists_across_processes_before_new_browser(tmp_path, monkeypatch):
    monkeypatch.setattr(host, "HOLD", tmp_path / "denied.json")
    browser = Mock(side_effect=AssertionError("Второй браузер запрещён"))
    monkeypatch.setattr(host, "browser", browser)
    monkeypatch.setattr(p, "registry", lambda: ({"sha256": "test"}, []))
    host.remember(p.Stop("HTTP 403 · POST moscow.petrovich.ru/__qrator/validate", 403))
    for control in (False, True):
        network = p.Network(10)
        with pytest.raises(p.Stop, match="Обращений к сайту нет") as exc:
            await host.Service().run(None, None, control, network)
        assert exc.value.http_status == 403 and network.report["access_hold"] == 1
    browser.assert_not_called()
    host.remember(p.Stop("Лимит", 429, retry_after=180))
    with pytest.raises(p.Stop) as exc:
        host.access_check(network)
    assert exc.value.retry_at > datetime.now(UTC) + timedelta(seconds=150)


async def test_legacy_or_duplicate_rejected():
    client = Mock(call_tool=AsyncMock())
    sdk = mcp.Catalog(client, None)
    sdk.found = ["603759"]
    sdk.completed.add("603758")
    for args in (
        {"action": "page"},
        {"action": "card", "code": "603758", "found": sdk.found},
        {"action": "card", "code": "999", "found": sdk.found},
    ):
        with pytest.raises(p.Stop):
            await sdk.request(args)
    client.call_tool.assert_not_awaited()


def test_operator_cannot_shorten_retry_after(tmp_path, monkeypatch):
    path = tmp_path / "petrovich-access.json"
    monkeypatch.setattr(diag, "SOCKET", tmp_path / "run" / "browser.sock")
    monkeypatch.setattr(host, "HOLD", path)
    pytest.importorskip("fcntl")
    host.remember(p.Stop("Лимит", 429, retry_after=60))
    with pytest.raises(SystemExit, match="Retry-After"):
        diag.confirm_access()
    assert path.is_file()
    host.remember(p.Stop("Запрет", 403))
    diag.confirm_access()
    assert not path.exists()


async def test_bound_mcp_transport_fresh(monkeypatch):
    import asyncio

    body, result = sample()
    sdk = SimpleNamespace(
        _INPAGE_FETCH_JS="script",
        _settings=SimpleNamespace(min_gap=2),
        parser=SimpleNamespace(
            looks_like_challenge=lambda _: False, _clean_text=lambda v: str(v or "")
        ),
    )

    async def evaluate(script, args):
        return json.dumps(dict(status=200, body=json.dumps(body)))

    page = Mock(evaluate=AsyncMock(side_effect=evaluate))
    watch = Mock(network=p.Network(10), ready=AsyncMock(), page=page)
    binding = mcp.Binding(watch, sdk)
    delay = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", delay)

    async def call(tool, args):
        assert tool == "petrovich_card" and args == {"product_id_or_url": "603758"}
        url = "https://api.petrovich.ru/catalog/v5/products/603758?city_code=msk&client_id=pet_site"
        await binding.evaluate("script", [url, 4000000, 25000])
        return SimpleNamespace(structured_content=result)

    request = dict(action="card", code="603758", found=["603758"])
    catalog = mcp.Catalog(SimpleNamespace(call_tool=call), binding)
    item = (await catalog.request(request))["item"]
    assert item["retail"] == "502.00" and watch.ready.await_count == 2
    assert delay.await_args.args[0] > 1.5
    with pytest.raises(p.Stop):
        await catalog.request(request)
    page.evaluate.assert_awaited_once()


@pytest.mark.parametrize("response", [401, 403, 429])
async def test_binding_refusal_no_tool_retry(response):
    sdk = SimpleNamespace(_INPAGE_FETCH_JS="script", _settings=SimpleNamespace(min_gap=2))
    page = Mock(
        evaluate=AsyncMock(return_value=json.dumps(dict(status=response, body="", retryAfter="62")))
    )
    watch = Mock(network=p.Network(10), ready=AsyncMock(), page=page)
    binding = mcp.Binding(watch, sdk)
    binding.last = 0

    async def call(*args):
        url = "https://api.petrovich.ru/catalog/v5/products/603758?city_code=msk&client_id=pet_site"
        await binding.evaluate("script", [url, 4000000, 25000])
        raise RuntimeError("приватная ошибка")

    catalog = mcp.Catalog(SimpleNamespace(call_tool=call), binding)
    with pytest.raises(p.Stop) as exc:
        await catalog.request(dict(action="card", code="603758", found=["603758"]))
    assert exc.value.http_status == response and exc.value.denied and exc.value.retry_after == 62
    assert "приватная" not in str(exc.value)
    page.evaluate.assert_awaited_once()


def test_no_live_legacy_path():
    for path in (
        p.__file__,
        host.__file__,
        mcp.__file__,
        diag.__file__,
        "scripts/diagnose_petrovich.py",
        "scripts/petrovich-browser.sh",
    ):
        text = Path(path).read_text(encoding="utf-8")
        for legacy in (
            "selenium",
            "headless",
            "chromedriver",
            "petrovich_archive",
            "getComputedStyle",
            "lxml",
            "httpx",
            "requests.get",
            "--no-sandbox",
            "chromium.launch",
            "--disable-setuid",
        ):
            assert legacy.lower() not in text.lower()


class Tools:
    def __init__(self):
        self.calls = []
        self.refusal = True
        self.invalid = False

    async def request(self, action, **kw):
        ident = kw.get("code")
        self.calls.append(ident or action)
        if action == "search":
            return {"found": ["603759", "603758", "603759"], "total": 18}
        assert action == "card"
        if ident == "603759" and self.refusal:
            raise p.Stop("Остановка HTTP 403", 403)
        if self.invalid and ident == "603759":
            raise p.SourceFormatError("Несовпадение единицы")
        body, result = sample(ident)
        if ident == "603759":
            result["price_rub"] = None
            body["data"]["product"]["price"].pop("retail")
        return {"item": parse(body, result, ident)}


async def test_persistent_mcp_queue_and_diagnostic(tmp_path, monkeypatch):
    page = Tools()

    async def save(key, entry, items):
        assert len(items) <= 1

    saved = {}

    def new():
        return p.Crawl(p.Network(30), "Москва", save, before=AsyncMock())

    with pytest.raises(p.Stop):
        await new().run([page], [], saved)
    assert saved[p.PLAN][0]["queue"] == ["603758", "603759"]
    assert set(saved) == {p.PLAN, "card-603758"}
    page.refusal = False
    await new().run([page], [], saved)
    assert page.calls == ["search", "603758", "603759", "603759"]
    with pytest.raises(p.SourceFormatError):
        await new().run([page], [], {"12106": [{"number": 1, "state": "products"}]})

    @asynccontextmanager
    async def session(path, network):
        assert network.owner == "control"
        yield [page]

    monkeypatch.setattr(p, "tabs", session)
    monkeypatch.setattr(diag, "REPORT", tmp_path)
    await diag.sample("local")
    result = json.loads((tmp_path / "mcp.json").read_text(encoding="utf8"))
    assert result["status"] == "control_only" and len(result["items"]) == 2


@pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужен изолированный PostgreSQL"
)
async def test_mcp_partial_real_publication(flow, monkeypatch):  # noqa: F811
    client, c = flow
    meta = dict(sha256="control", categories=2775, complete=False)
    monkeypatch.setattr(p, "registry", lambda: (meta, []))
    key = "mcp" + uuid4().hex[:12]
    monkeypatch.setitem(c.import_price.listings, key, c.import_price.listings[p.KEY])
    sid = await c.listings.register(
        key,
        "Контроль " + key,
        f"https://{key}.example/",
        dict(p.profile(meta), adapter=key, code=key),
    )
    page = Tools()

    @asynccontextmanager
    async def session(path, network):
        yield [page]

    monkeypatch.setattr(p, "tabs", session)

    async def run():
        ident = await c.jobs.enqueue(sid, "operator")
        return ident, await consume(c, str(ident))

    async def state():
        async with c.engine.connect() as db:
            rows = (
                await db.execute(
                    select(
                        offers.c.source_item_key,
                        offers.c.id,
                        offers.c.product_id,
                        offers.c.current_version_id,
                        versions.c.retail_price,
                    )
                    .join(versions, versions.c.id == offers.c.current_version_id)
                    .where(offers.c.source_id == sid)
                )
            ).all()
            return {r.source_item_key: r for r in rows}

    ident = await c.jobs.enqueue(sid, "operator")
    with pytest.raises(p.Stop, match="403"):
        await consume(c, str(ident))
    failed = await c.jobs.get(ident)
    assert failed["status"] == "failed" and not await state()
    assert failed["progress"]["cards_saved"] == 1
    assert (await c.listings.latest(sid))["can_resume"]
    page.refusal = False
    assert await c.listings.control(ident, "operator", True) == ident
    accepted = await consume(c, str(ident))
    assert accepted["status"] == "succeeded", accepted
    assert page.calls == ["search", "603758", "603759", "603759"]
    progress = accepted["progress"]
    assert progress["incomplete"] and progress["completed"] == 0 and progress["cards_saved"] == 2
    assert (
        progress["retail_prices"] == 1
        and progress["missing_prices"] == 1
        and progress["pairs"] == 12
    )
    first = await state()
    assert len(first) == 2 and first["603758"].retail_price == 502
    assert first["603759"].retail_price is None
    assert not (await c.listings.latest(sid))["can_resume"]
    assert (await c.catalog.get_source(sid))["next_refresh_at"] is None
    assert (await run())[1]["status"] == "succeeded"
    assert await state() == first
    page.invalid = True
    partial_id, partial = await run()
    assert partial["progress"]["cards_failed"] == 1 and partial["progress"]["pending_cards"] == 1
    assert await state() == first
    assert (await c.listings.latest(sid))["can_resume"]
    page.invalid = False
    resumed = await c.listings.control(partial_id, "operator", True)
    result = await consume(c, str(resumed))
    assert result["status"] == "succeeded" and await state() == first
    assert (await c.catalog.get_source(sid))["refresh_interval_hours"] == 0
