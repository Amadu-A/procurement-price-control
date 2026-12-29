# tests/test_specification_search_modes.py
"""Контрольные точки, деградация поиска и её отображение без внешних запросов."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import expect

from app.application.specification_name_matching import SearchUnavailable, SpecificationNames
from app.application.specification_pricing import SpecificationPricing
from app.domain.specification_inputs import prepare
from app.domain.specification_onec import compact, enrich
from app.domain.specification_review import initial, make_registry, merge_document, present, totals
from app.infrastructure.specification_io import rows
from app.main import create_app
from app.presentation.web import NAV, templates
from tests.test_specification_article_priority import product, tariff
from tests.test_specification_browser import API, FORM, FixtureAPI, chromium, form, upload  # noqa: F401


@pytest.fixture
def pricing():
    source = [
        dict(Caption="Кран Atlas Ду15", Article="AB-01"),
        dict(Caption="Кран Atlas Ду20"),
        dict(Caption="Кран Atlas Ду25"),
    ]
    doc = dict(items=[dict(source=dict(s, Quantity=1, Units="шт", Brand="Atlas")) for s in source])
    documents = AsyncMock()
    documents.load.return_value = doc, [2, 3, 4], rows(doc, 10)
    documents.checkpoint.return_value = {}
    models, vectors, catalog, jobs = AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
    models.embed.return_value = [[1]]
    vectors.current.return_value = ("physical_one", True)
    vectors.search.return_value = [[]]
    catalog.articles.return_value = {"ab-01": ["AB-01"]}
    catalog.cards.return_value = {"AB-01": product("AB-01")}
    catalog.commercial.return_value = ({"AB-01": [tariff("AB-01")]}, {})
    catalog.additional_candidates.return_value = {}
    catalog.export_products.return_value = {}
    settings = SimpleNamespace(spec_embedding_batch=1, spec_top_k=2, catalog_origin="")
    names = SpecificationNames(models, vectors, catalog, settings)

    async def extract(items, cache, save):
        for r in items:
            cache.setdefault(
                str(r["row_id"]), dict(**prepare(r, []), attempts=[], status="extracted")
            )

    names.extract = extract
    app = SpecificationPricing(documents, catalog, names, vectors, jobs, settings)
    options = dict(
        articles=True,
        names=True,
        comparison_currency="RUB",
        budget=False,
        tax_comparison_mode="estimate",
    )
    return app, dict(parameters=options, lease_token=uuid4()), doc


@pytest.mark.parametrize("failure", ["sample", "identity", "verify"])
async def test_local_mode_never_uses_sample_or_failed_index(pricing, failure):
    app, job, doc = pricing
    if failure == "sample":
        app.vectors.current.return_value = ("test_sample", False)
    elif failure == "identity":
        app.names.models.identity.side_effect = TimeoutError()
    else:
        app.vectors.verify.side_effect = SearchUnavailable("нельзя публиковать внутренние данные")
    await app.execute(job)
    if failure == "sample":
        app.names.models.identity.assert_not_awaited()
    app.vectors.search.assert_not_awaited()
    app.names.models.embed.assert_not_awaited()
    app.catalog.additional_candidates.assert_awaited()
    assert doc["items"][0]["pricing"]["offer_id"] == "AB-01"
    summary = app.jobs.finish.await_args.args[1]
    assert summary["search_mode"] == "local" and "локальный каталог" in summary["warning"]
    assert "внутренние" not in summary["warning"]
    registry = make_registry(doc, [2, 3, 4])
    assert present(registry[1], initial())["search_warning"]
    merge_document(doc, registry, initial())
    onec = compact(enrich(doc))
    assert onec["pricing_summary"]["warnings"] == [summary["warning"]]
    assert onec["items"][0]["pricing"]["reason_code"] == "priced"
    unmatched = onec["items"][1]["pricing"]
    assert unmatched["reason_code"] == "source_failed"
    assert "локальный каталог" in unmatched["reason"]


async def test_mid_search_failure_then_resume_and_switch_collection(pricing):
    app, job, doc = pricing
    app.vectors.search.side_effect = [[[]], TimeoutError()]
    await app.execute(job)
    assert app.vectors.search.await_count == 2
    assert app.jobs.finish.await_args.args[1]["search_mode"] == "mixed"
    progress = [call.kwargs for call in app.jobs.pulse.await_args_list]
    assert any(p["search_collection"] == "physical_one" for p in progress)
    assert progress[-1]["search_collection"] is None
    assert "локальный каталог" in progress[-1]["warning"]
    assert [r["characteristic_extraction"]["vector_error"] for r in doc["items"]] == [
        False,
        True,
        True,
    ]
    app.vectors.search.side_effect = None
    await app.execute(job)
    assert app.vectors.search.await_count == 4  # восстановлены только неполные строки
    assert not app.jobs.finish.await_args.args[1]["warning"]
    app.vectors.current.return_value = ("physical_two", True)
    app.vectors.search.reset_mock()
    await app.execute(job)
    assert [call.args[0] for call in app.vectors.search.await_args_list] == ["physical_two"] * 3
    app.catalog.articles.assert_awaited_once()
    assert app.jobs.finish.await_args.args[1]["search_mode"] == "semantic"
    assert not any(r["characteristic_extraction"]["vector_error"] for r in doc["items"])


async def test_failed_refill_does_not_rank_a_partial_page(pricing):
    app, job, doc = pricing
    app.vectors.search.side_effect = [[[("AB-01", 0.8), ("archived", 0.6)]], SearchUnavailable()]
    await app.execute(job)
    assert app.vectors.search.await_count == 2
    first = doc["items"][0]
    assert first["pricing"]["offer_id"] == "AB-01"
    assert first["characteristic_extraction"]["channels"]["vector"] == 0
    assert app.jobs.finish.await_args.args[1]["search_mode"] == "local"


def test_legacy_warning_does_not_invalidate_approval():
    baseline = dict(currency="RUB", budget=True)
    old_progress = dict(baseline, warning="Поиск по неполному тестовому индексу")
    assert totals([], initial(), old_progress) == totals([], initial(), baseline)


async def test_catalog_failure_does_not_erase_vector_warning_or_exact_match(pricing):
    app, job, doc = pricing
    app.vectors.search.side_effect = SearchUnavailable()
    app.catalog.additional_candidates.side_effect = TimeoutError()
    await app.execute(job)
    summary = app.jobs.finish.await_args.args[1]
    assert "локальный каталог" in summary["warning"]
    assert "не полностью" in summary["warning"]
    assert doc["items"][0]["pricing"]["offer_id"] == "AB-01"
    assert doc["items"][1]["characteristic_extraction"]["catalog_error"]
    assert "не полностью" in doc["items"][1]["pricing"]["reason"]


def test_index_status_api(settings):
    app = create_app(settings)
    status = dict(
        qdrant_available=True,
        embedding_available=True,
        compatible=False,
        mode="local",
        reason="Несовместимый формат",
        collection="physical_one",
        complete=True,
    )
    app.state.container.indexing.status = AsyncMock(return_value=status)
    with TestClient(app) as client:
        response = client.get(
            API + "/index", headers={"X-API-Key": settings.onec_api_key.get_secret_value()}
        )
    assert response.status_code == 200 and response.json() == status
    assert "no-store" in response.headers["cache-control"]


def test_index_panel(chromium):  # noqa: F811
    api = FixtureAPI()
    api.html = templates.get_template("settings.html").render(
        title="Настройки", csrf="test", operator=True, nav=NAV, request={"url": {"path": FORM}}
    )
    status = dict(
        qdrant_available=True,
        embedding_available=True,
        compatible=False,
        mode="local",
        reason="Несовместимый формат",
        collection="physical_one",
        complete=True,
        checked_at="2026-01-01T10:12:34Z",
        oldest_pending_id="abc",
        pending_seconds=483,
        active=3,
        indexed=3,
        pending=1,
        job_status="running",
        last_error="Ошибка записи",
        job=dict(mode="full", stage="Сверка", total=3, processed=3, verified=2, embedded=3),
    )
    with chromium.new_context(offline=True, service_workers="block") as context:
        context.route("**/*", api.serve)
        page = context.new_page()
        page.route(
            "**/api/v1/characteristics?*", lambda r: r.fulfill(json=dict(rows=[], duplicates=[]))
        )
        page.route("**/index", lambda r: r.fulfill(json=status))
        page.goto("https://spec.test" + FORM)
        panel = page.locator("#product-index")
        for key, text in {
            "mode": "Локальный каталог",
            "compatible": "Несовместимы",
            "collection": "physical_one",
            "qdrant_available": "Доступен",
            "embedding_available": "Доступен",
            "pending_seconds": "8 мин 3 с",
            "oldest_pending_id": "abc",
            "checked_at": "10:12:34 UTC",
            "last_error": "Ошибка записи",
            "job": "проверено 2",
        }.items():
            expect(panel.locator(f"[data-index={key}]")).to_contain_text(text)
        expect(panel.locator("button")).to_be_disabled()


def test_form_explicitly_reports_local_search(form):  # noqa: F811
    page, api = form
    warning = "Использован локальный каталог"
    api.rows[0]["automatic"]["search_warning"] = warning
    page.route(
        "**/index", lambda r: r.fulfill(json=dict(complete=True, mode="local", reason="Сбой"))
    )
    page.route(
        "**/test",
        lambda r: r.fulfill(
            json=dict(
                status="succeeded", filename="test.xlsx", progress=dict(total=1, warning=warning)
            )
        ),
    )
    page.reload()
    expect(page.locator("#spec-index-hint")).to_contain_text("локальным каталогом")
    upload(page)
    page.locator("#spec-upload [type=submit]").click()
    expect(page.locator("#spec-result [data-warning]")).to_contain_text(warning)
    expect(page.locator("#spec-review tbody")).to_contain_text("Поиск ограничен")
