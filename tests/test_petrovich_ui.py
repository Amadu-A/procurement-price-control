# tests/test_petrovich_ui.py
"""Остановка до первого раздела и продолжение со страницами. Запросов к магазину нет."""

from datetime import timedelta
from urllib.parse import urlsplit

from playwright.sync_api import expect

from app.presentation.web import WEB, templates
from tests.test_petrovich_schedule import SLOT, source
from tests.test_specification_browser import chromium  # noqa: F401

DENIED = "Сайт ограничил доступ до загрузки каталога. Товары и цены не изменены"
ERROR = "HTTP 403 · xhr · POST moscow.petrovich.ru/__qrator/validate"


def stopped():
    return dict(
        id="job",
        status="failed",
        error=ERROR,
        created_at=SLOT,
        started_at=SLOT,
        updated_at=SLOT,
        progress=dict(
            stage="Обход остановлен",
            pages=0,
            incomplete=True,
            blocked=True,
            retry_at=(SLOT + timedelta(seconds=1)).isoformat(),
        ),
        can_resume=False,
        access_denied_before_catalog=True,
    )


def render_card(job):
    owner = dict(id="org", name="СТД «Петрович»", offer_count=0, files=[], agreement_count=0)
    series = dict(source(), id="source", last_error=job.get("error"), latest_job=job)
    return templates.get_template("suppliers.html").render(
        rows=[owner], connections={"org": [series]}, operator=True, csrf="test"
    )


def test_legacy_delay_hidden_and_details_retained_in_journal():
    job = stopped()
    card = render_card(job)
    assert DENIED in card and "Продолжить обход" not in card
    assert DENIED not in render_card(dict(job, access_denied_before_catalog=False))
    for operator in (True, False):
        body = templates.get_template("prices.html").render(
            jobs=[job], operator=operator, supplier_timezone="Europe/Moscow"
        )
        assert ERROR not in body and "Повтор" not in body
        assert ("/journal#listing-job" in body) == operator
    assert "/journal#listing-job" in card and ERROR not in card and "Повтор" not in card
    row = dict(
        listing=True,
        created_at=SLOT,
        job_id="job",
        action="price_import",
        result="failed",
        details=dict(job["progress"], error=ERROR),
    )
    journal = templates.get_template("journal.html").render(rows=[row, row])
    assert journal.count('id="listing-job"') == 1
    assert ERROR in journal and "Повтор" not in journal


def test_listing_reload_wait_and_resume(chromium):  # noqa: F811
    job = stopped()
    calls = []

    def serve(route):
        req = route.request
        url = urlsplit(req.url)
        assert url.hostname == "prices.test"
        if url.path.startswith("/static/"):
            return route.fulfill(path=WEB / url.path.lstrip("/"))
        if url.path == "/suppliers":
            return route.fulfill(body=render_card(job), content_type="text/html; charset=utf-8")
        if req.method == "POST":
            assert req.headers["x-csrf-token"] == "test"
            calls.append(url.path)
            job.update(status="running", progress=dict(stage="Сбор страниц каталога", pages=2))
            return route.fulfill(json=dict(id="job"))
        assert url.path == "/api/v1/jobs/job"
        return route.fulfill(
            json=dict(status="running", progress=dict(stage="Сбор страниц каталога", pages=3))
        )

    page = chromium.new_page()
    try:
        page.route("**/*", serve)
        page.clock.install(time=SLOT)
        page.goto("http://prices.test/suppliers#listing-source")
        page.reload()
        section = page.locator("[data-listing]")
        fresh = section.get_by_role("button", name="Обновить каталог")
        resume = section.get_by_role("button", name="Продолжить обход")
        expect(section).to_contain_text(DENIED)
        expect(resume).to_have_count(0)
        expect(fresh).to_be_enabled()
        job.update(can_resume=True, access_denied_before_catalog=False)
        job["progress"].update(
            pages=2, supplier_retry_at=(SLOT + timedelta(seconds=37)).isoformat()
        )
        page.reload()
        expect(section).not_to_contain_text(DENIED)
        expect(section).to_contain_text("26.12.2026 00:05:37 МСК")
        expect(fresh).to_be_disabled()
        expect(resume).to_be_disabled()
        page.clock.fast_forward(38000)
        expect(fresh).to_be_enabled()
        expect(resume).to_be_enabled()
        assert not calls
        resume.click()
        expect(section.get_by_role("button", name="Остановить обход")).to_be_visible()
        expect(section.locator('[data-listing-metric="pages"]')).to_have_text("3")
        assert calls == ["/api/v1/jobs/job/listing/resume"]
    finally:
        page.close()
