# tests/test_metallservis_ui.py
"""Карточка поставщика МЕТАЛЛСЕРВИС, история документов и ручные действия оператора."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from lxml import html

from app.presentation import web

MASTER, OWNER, OTHER = uuid4(), uuid4(), uuid4()
URL = "https://mc.ru/price/msk"
SERIES = [
    dict(
        key="lists",
        vendor="metallservis",
        title="Листовой прокат",
        filename="list.xls",
        stamp="2026-12-28",
        book_time="2026-12-28T11:03:00+03:00",
        status="accepted",
        count=468,
        variants=541,
        zeroes=1,
        sha256="a" * 64,
        url="https://mc.ru/prices/metserv.zip?v=2",
    )
]


async def _render(operator=True, active=False, extra=False):
    now = datetime(2026, 12, 30, 8, 15, tzinfo=UTC)
    source = dict(
        id=MASTER,
        supplier_id=OWNER,
        name="Прайсы МЕТАЛЛСЕРВИС",
        adapter="metallservis",
        code="metallservis",
        parser="metallservis",
        config=dict(parser="metallservis", metallservis_status=SERIES),
        kind="xlsx",
        url=URL,
        enabled=True,
        connection_ok=True,
        connection_http_status=200,
        refresh_interval_hours=168,
        refresh_weekday=5,
        refresh_time="07:00",
        accepted_at=now,
        last_checked_at=now,
        next_refresh_at=datetime(2027, 1, 2, 4, tzinfo=UTC),
    )
    sources = [source]
    if extra:
        sources.append(
            dict(
                source,
                id=OTHER,
                name="Отдельный прайс",
                code="other",
                adapter="http",
                parser="xlsx",
                config={},
            )
        )
    owner = dict(
        id=OWNER, name="МЕТАЛЛСЕРВИС", files=[], agreement_count=0, offer_count=20, online=True
    )
    job = dict(
        id=uuid4(),
        source_id=MASTER,
        status="running" if active else "succeeded",
        created_at=now,
        kind="refresh",
        actor="scheduler",
        progress=dict(series=SERIES),
        error=None,
    )
    catalog = SimpleNamespace(
        source_list=AsyncMock(return_value=sources),
        supplier_list=AsyncMock(return_value=[owner]),
        latest_source_jobs=AsyncMock(return_value=[job]),
        supplier_choices=AsyncMock(return_value=[owner]),
        source_choices=AsyncMock(return_value=sources),
        job_list=AsyncMock(return_value=[job]),
    )
    container = SimpleNamespace(
        catalog=catalog, settings=SimpleNamespace(supplier_timezone="Europe/Moscow")
    )
    request = SimpleNamespace(
        session=dict(operator=operator, csrf="test"),
        app=SimpleNamespace(state=SimpleNamespace(container=container)),
        url=SimpleNamespace(path="/suppliers"),
    )
    page = (await web.suppliers(request, "")).body.decode()
    request.url.path = "/prices"
    prices = (await web.prices(request)).body.decode()
    assert f'value="{MASTER}"' not in prices
    if extra and operator:
        assert f'value="{OTHER}"' in prices
    history = (await web.prices(request, MASTER)).body.decode()
    catalog.job_list.assert_awaited_with(source_id=MASTER)
    return {"/suppliers": page, "/prices": history}


async def test_calendar_and_book_times():
    pages = await _render()
    for page in pages.values():
        assert "Листовой прокат" in page and "list.xls" in page
        assert "Прайсы АДЛ" not in page
        assert "строк 468" in page and "вариантов 541" in page and "нулевых цен 1" in page
        assert "28.12.2026 11:03" in page and "https://mc.ru/prices/metserv.zip?v=2" in page
    assert "Прайсы МЕТАЛЛСЕРВИС" in pages["/prices"]
    body = pages["/suppliers"]
    assert "02.01.2027 07:00" in body and "Москва" in body
    card = html.fromstring(body)
    assert card.xpath("//article//input[@name='price_url' and @readonly]/@value") == [URL]
    assert card.xpath("//article//button[@data-metallservis-check]")
    assert not card.xpath(
        "//article//textarea[@name='config'] | //article//input[@name='auth_required']"
    )
    assert "data-source-editor" not in (await _render(operator=False))["/suppliers"]
    running = html.fromstring((await _render(active=True))["/suppliers"])
    assert running.xpath("//button[@data-refresh-supplier and @disabled]")
    assert running.xpath("//button[@data-metallservis-check and @disabled]")


def test_failed_book_does_not_claim_partial_publication():
    source = dict(adapter="metallservis", config={}, accepted_at=datetime.now(UTC))
    failed = dict(status="error", reason="Ошибка чтения")
    state = web._series_result(
        source, dict(status="succeeded", progress=dict(series=[*SERIES, failed]))
    )
    assert state["message"] == "Ошибка обновления" and state["error"] == "Ошибка чтения"
    assert not web.metallservis_evidence("https://mc.ru.example.org/prices/metserv.zip")
    assert not web.metallservis_evidence("https://mc.ru/another.zip")
