# tests/test_specification_browser.py
"""Проверки формы в Chromium с серверной проекцией тестовых строк и без доступа к сети."""

import os
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Browser, Page, Route, expect, sync_playwright

from app.application.specification_review import response
from app.domain.seller_evidence import tariff_notes
from app.domain.specification_recalculation import propose
from app.domain.specification_review import EMPTY, initial
from app.presentation.web import NAV, WEB, templates

FORM = "/specification-pricing"
API = "/api/v1" + FORM
JOB = dict(
    id="test",
    filename="selection.xlsx",
    parameters={},
    progress={"budget": True, "currency": "RUB"},
)


def source():
    """Минимальная строка реестра без принятой цены и сведений поставщика."""
    return dict(
        name="Шкаф напольный",
        quantity="1",
        unit="шт.",
        row_id="0",
        excel_row=2,
        choices=[],
        automatic=EMPTY
        | dict(
            mapper_conflicts=[],
            warnings=[],
            status="not_found",
            match_status="insufficient",
            pricing_eligibility="excluded",
            order_allowed=False,
            requires_confirmation=True,
            reason="",
        ),
    )


def cabinet(name: str, amount: str | None) -> dict:
    """Местный вариант, который можно принять для бюджета только вручную."""
    return source()["automatic"] | dict(
        offer_id=name,
        offer_version_id=name + "v",
        product_id=name,
        supplier_id="seller",
        product_name=name,
        supplier_name="Поставщик",
        total=amount,
        purchase_price=amount,
        currency="RUB",
        actual_quantity="1",
        supplier_quantity="1",
        supplier_unit="шт.",
        manual_only=True,
        selectable=False,
        status="reference",
        estimation_reasons=[],
        match_status="conflict",
        pricing_eligibility="reference_only",
        reason="Требуется проверка размеров",
    )


@pytest.fixture(scope="module")
def chromium():
    """Используем существующий браузер проекта или локальный Chromium без установки."""
    if grid := os.getenv("PPC_TEST_GRID_URL"):
        from app.infrastructure.sources.browser import BrowserPublication

        with BrowserPublication(grid).browser(30) as browser:
            yield browser
        return
    with sync_playwright() as pw:
        channel = "msedge" if sys.platform == "win32" else "chromium"
        if channel == "chromium" and not Path(pw.chromium.executable_path).is_file():
            pytest.skip("Нужен локальный Chromium или PPC_TEST_GRID_URL")
        with pw.chromium.launch(channel=channel) as browser:
            yield browser


class FixtureAPI:
    """Отвечает через route.fulfill, сохраняя реальные параметры браузера для проверки."""

    def __init__(self):
        """На каждую вкладку создаём отдельный локальный снимок."""
        self.state = initial()
        self.rows = [source()]
        self.uploads = []
        self.searches = []
        self.changes = []
        self.balance = 12
        self.html = templates.get_template("specification_pricing.html").render(
            title="Заполнение цен",
            csrf="test",
            operator=True,
            nav=NAV,
            request={"url": {"path": FORM}},
        )

    def serve(self, route: Route):
        """Обслуживаем только локальные файлы и явные подмены, включая баланс."""
        request = route.request
        url = urlsplit(request.url)
        assert url.hostname == "spec.test"
        path = url.path
        if path == FORM:
            return route.fulfill(body=self.html, content_type="text/html; charset=utf-8")
        if path.startswith("/static/"):
            return route.fulfill(path=WEB / path.lstrip("/"))
        assert path.startswith(API)
        data = self.api(path[len(API) :], parse_qs(url.query), request)
        route.fulfill(json=data)

    def api(self, path, query, request):
        """Применяем выбор к синтетическим данным без очереди, БД и запуска поставщиков."""
        if path == "/index":
            return {"complete": True}
        if path == "/kimi/balance":
            return {"available_balance": str(self.balance)}
        if path == "/preview":
            return {"total": len(self.rows)}
        if path == "":
            self.uploads.append(query)
            if "web" in query:
                self.state["web"] = dict(mode=query["web_mode"][0], status="completed", total=1)
            return {"job_id": JOB["id"]}
        if path == "/test":
            return dict(
                status="succeeded", filename=JOB["filename"], progress={"total": len(self.rows)}
            )
        if path == "/test/characteristics.json":
            return {
                "items": [
                    dict(row_id=i, name=r["name"], characteristics=[])
                    for i, r in enumerate(self.rows)
                ]
            }
        if path == "/test/internet":
            payload = request.post_data_json
            self.searches.append(payload)
            self.state["web"] = dict(
                mode=payload["mode"], single="row_id" in payload, status="completed", total=1
            )
        elif path == "/test/selection":
            payload = request.post_data_json
            self.changes.append(payload)
            self.state, _ = propose(self.rows, self.state, payload)
            self.state.update(status="draft", revision=self.state["revision"] + 1)
        elif path == "/test/approve":
            self.state.update(status="approved", revision=self.state["revision"] + 1)
        elif path == "/test/result.xlsx":
            assert query == {"revision": [str(self.state["revision"])]}
            return {}
        else:
            assert path == "/test/review"
        return response(JOB, self.rows, self.state)


@pytest.fixture
def form(chromium: Browser):
    """Блокируем внешние обращения до открытия вкладки, проверяем ошибки JavaScript."""
    api = FixtureAPI()
    errors = []
    with chromium.new_context(offline=True, service_workers="block", locale="ru-RU") as context:
        context.route("**/*", api.serve)
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto("https://spec.test" + FORM)
        expect(page.locator("[data-balance]")).to_contain_text("12,00")
        yield page, api
    assert not errors


def upload(page: Page):
    """Проверяем запрос формы после завершения предварительной проверки файла."""
    page.locator("#spec-file").set_input_files(
        {"name": JOB["filename"], "mimeType": "application/octet-stream", "buffer": b"test"}
    )
    expect(page.locator("#spec-upload [type=submit]")).to_be_enabled()


@pytest.mark.parametrize("mode", ["no_local_offers", "all"])
def test_upload_mode_and_restore(form, mode):
    """Проверяем выбор режима, опрос баланса и восстановление после перезагрузки."""
    page, api = form
    web, empty = page.locator("[name=web]"), page.locator("[name=web_empty]")
    expect(web).not_to_be_checked()
    expect(empty).not_to_be_checked()
    expect(empty).to_be_disabled()
    web.check()
    upload(page)
    expect(empty).to_be_enabled()
    expect(empty).to_be_checked()
    empty.uncheck()
    web.uncheck()
    expect(empty).not_to_be_checked()
    expect(empty).to_be_disabled()
    web.check()
    expect(empty).to_be_checked()
    if mode == "all":
        empty.uncheck()
        api.balance = 8
        page.locator("[data-balance-refresh]").click()
        expect(page.locator("[data-balance]")).to_contain_text("8,00")
        expect(empty).not_to_be_checked()
    assert not api.uploads and not api.searches
    expected = "для всех позиций" if mode == "all" else "для позиций без предложений"
    expect(page.locator("#spec-upload [type=submit]")).to_contain_text(expected)
    page.locator("#spec-upload [type=submit]").click()
    expect(page.locator("#spec-review")).to_be_visible()
    assert api.uploads == [{"web": ["true"], "web_mode": [mode]}]
    page.reload()
    expect(page.locator("#spec-review")).to_be_visible()
    expect(web).to_be_checked()
    expect(empty).to_be_checked(checked=mode == "no_local_offers")
    page.locator("[data-remove]").click()
    expect(web).not_to_be_checked()
    expect(empty).not_to_be_checked()
    expect(empty).to_be_disabled()
    assert not api.searches


def test_after_local_and_single_row(form):
    """Точечный запрос без галочки и режим запуска после локального расчёта независимы."""
    page, api = form
    upload(page)
    page.locator("#spec-upload [type=submit]").click()
    start = page.locator("[data-online-start]")
    expect(page.locator("#spec-review")).to_be_visible()
    expect(start).to_be_hidden()
    assert api.uploads == [{}]
    page.locator(".spec-web-link").click()
    expect(page.locator("[data-web-progress]")).to_be_visible()
    assert api.searches[-1]["row_id"] == "0" and not api.searches[-1]["web"]
    expect(page.locator("[name=web]")).not_to_be_checked()
    page.locator("[name=web]").check()
    expect(start).to_contain_text("без предложений")
    with page.expect_response("**/internet"):
        start.click()
    assert api.searches[-1]["mode"] == "no_local_offers"
    page.locator("[name=web_empty]").uncheck()
    expect(start).to_contain_text("все позиции")
    with page.expect_response("**/internet"):
        start.click()
    assert api.searches[-1]["mode"] == "all"
    assert len(api.searches) == 3 and all("row_id" not in p and p["web"] for p in api.searches[1:])


def test_progress_does_not_restore_default(form):
    """Обновление таблицы и завершение старого поиска не изменяют настройку следующего."""
    page, api = form
    upload(page)
    api.state["web"] = dict(mode="no_local_offers", status="running", total=1)
    page.locator("#spec-upload [type=submit]").click()
    empty = page.locator("[name=web_empty]")
    expect(empty).to_be_checked()
    empty.uncheck()
    api.rows[0]["nearest"] = dict(product_id="a", product_name="Похожий шкаф")
    api.state["web"].update(status="completed", processed=1)
    expect(page.locator("tbody")).to_contain_text("Похожий шкаф", timeout=9000)
    expect(empty).not_to_be_checked()
    expect(page.locator("[data-online-start]")).to_contain_text("все позиции")
    assert not api.searches


@pytest.mark.parametrize("dual", [False, True])
def test_closed_menu_matches_server_and_revision(form, dual):
    """Локальный кандидат, ручная замена и снятие в одной или двух колонках."""
    page, api = form
    api.rows[0]["choices"] = [cabinet("Шкаф А", "68380"), cabinet("Шкаф Б", "14640")]
    if dual:
        api.state["web"] = dict(mode="all", status="completed", total=1)
        offer = cabinet("Из интернета", "1500") | dict(
            source_type="web", source_url="https://store.example/item", verified=False
        )
        api.state["online"] = {"0": dict(status="partial", choices=[offer])}
    upload(page)
    page.locator("#spec-upload [type=submit]").click()
    trigger = page.locator('[data-side-name="local"] [data-select]')
    excel = page.locator("[data-excel]")
    gray = page.locator("[data-total=unconfirmed]")
    total = page.locator("[data-total=budget_total]")
    expect(trigger).to_contain_text("Шкаф А")
    expect(excel).to_have_attribute("href", API + "/test/result.xlsx?revision=0")
    expect(gray).to_have_text("68 380,00 ₽")
    expect(total).to_have_text("0,00 ₽")
    trigger.click()
    option = page.locator(".spec-menu__product").last
    option.hover()
    page.keyboard.press("Escape")
    expect(trigger).to_contain_text("Шкаф А")
    assert not api.changes
    trigger.click()
    option.click()
    expect(trigger).to_contain_text("Шкаф Б")
    expect(gray).to_have_text("0,00 ₽")
    expect(total).to_have_text("14 640,00 ₽")
    expect(excel).to_have_attribute("href", API + "/test/result.xlsx?revision=1")
    trigger.click()
    page.get_by_role("button", name="Оставить без цены").click()
    expect(trigger).to_contain_text("Без цены")
    page.reload()
    expect(trigger).to_contain_text("Без цены")
    expect(page.locator("tbody")).not_to_contain_text("Из интернета")
    expect(gray).to_have_text("0,00 ₽")
    expect(total).to_have_text("0,00 ₽")
    expect(excel).to_have_attribute("href", API + "/test/result.xlsx?revision=2")
    trigger.click()
    page.get_by_role("button", name="Вернуть автоматический выбор").click()
    expect(gray).to_have_text("68 380,00 ₽")
    with page.expect_download():
        page.locator("[data-approve]").click()
    expect(excel).to_be_hidden()
    expect(trigger).to_contain_text("Шкаф А")
    expect(gray).to_have_text("68 380,00 ₽")
    expect(total).to_have_text("0,00 ₽")
    assert not api.searches


def test_tariff_details_and_no_results(form):
    """Неразличимые цены видны в деталях без подстановки минимума, ошибки сети пояснены."""
    page, api = form
    api.rows.append(source() | dict(row_id="1", excel_row=3))
    api.state["web"] = dict(mode="all", status="completed", total=2)
    offer = cabinet("Шкаф с двумя тарифами", None) | dict(
        source_type="web",
        source_url="https://store.example/catalog/cabinet",
        verified=False,
        manual_only=False,
        reason="Не подтверждён тариф",
        tariff_decision={"status": "ambiguous", "reason": "Уточните способ оплаты"},
        tariff_options=[
            dict(label="Наличные", amount="110", currency="RUB", unit="шт."),
            dict(label="Безналичный расчёт", amount="132", currency="RUB", unit="шт."),
        ],
    )
    offer["warnings"] = tariff_notes(offer)
    api.state["online"] = {
        "0": dict(status="partial", choices=[offer]),
        "1": dict(
            status="error",
            choices=[],
            reason="Подходящих предложений нет. Карточка недоступна · HTTP 403",
        ),
    }
    upload(page)
    page.locator("#spec-upload [type=submit]").click()
    row = page.locator("tbody tr").first
    expect(row).to_contain_text("Несколько тарифов")
    expect(row).not_to_contain_text("110")
    expect(page.locator("[data-unpriced-count]")).to_have_text("1")
    expect(page.locator("[data-total=including_unconfirmed]")).to_have_text("0,00 ₽")
    empty = page.locator("tbody tr").last
    expect(empty).to_contain_text("Подходящих предложений нет")
    expect(empty).to_contain_text("HTTP 403")
    row.locator("[data-select]").click()
    page.locator("#spec-menu summary").click()
    details = page.locator("#spec-menu details")
    expect(details).to_contain_text("Наличные · 110 RUB / шт.")
    expect(details).to_contain_text("Безналичный расчёт · 132 RUB / шт.")
    expect(page.locator(".spec-menu__product")).to_be_disabled()
