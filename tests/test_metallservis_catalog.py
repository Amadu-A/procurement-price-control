# tests/test_metallservis_catalog.py
"""Выдача московского прайса, действующие координаты ячеек и история цен."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from fastapi import HTTPException
from lxml import html
from playwright.sync_api import expect
from sqlalchemy.dialects import postgresql

from app.application.supplier_connections import SourceChange
from app.domain import metallservis
from app.infrastructure.database.catalog import Catalog, CurrentPrices, metallservis_products
from app.infrastructure.database.jobs import Conflict
from app.presentation import catalog_api, web
from app.presentation.responses import CatalogItem, OfferResult
from tests.test_specification_browser import chromium  # noqa: F401

ARCHIVE = "https://mc.ru/prices/metserv.zip"


def _terms(prices=("59990", "55990", "58990", "55990"), **changes):
    return {
        "metallservis": True,
        "unit": "т",
        "variant": "2",
        "label": "Толщина 2 мм",
        "prices": list(prices),
        "filename": "listovojprokat.xls",
        "url": ARCHIVE,
        "book_time": "2026-12-28T07:00:00",
        "occurrences": [
            dict(address=f"A{i}", price_address=f"D{i}", price=price, sheet="Лист")
            for i, price in enumerate(prices, 12)
        ],
        **changes,
    }


async def _views(terms, *, previous=None):
    detail = dict(id=uuid4(), name="Сталь листовая", mpn=None, unit="т", attributes={})
    unit = terms["unit"]
    pack = unit == "тыс.шт"
    value = Decimal(terms["prices"][0]) if len(terms["prices"]) == 1 else None
    fields = dict(
        currency="RUB",
        vat_mode="included",
        price_unit="шт" if pack else unit,
        price_quantity=1000 if pack else 1,
        price_status="numeric" if value else "missing",
        source_terms=previous or terms,
        price_with_vat=value,
        listed_price=value,
        price_without_vat=None,
        retail_price=None,
        wholesale_price=None,
        vat_rate=None,
        lead_time_days=None,
        pack_quantity=None,
        available_quantity=None,
    )
    offer = dict(
        id=uuid4(),
        product_id=detail["id"],
        supplier_id=uuid4(),
        supplier_name="МЕТАЛЛСЕРВИС",
        supplier_article=None,
        source_id=uuid4(),
        source_name="Москва",
        source_kind="xlsx",
        source_item_key="metallservis:внутренний",
        original_name="Сталь листовая Ст3",
        is_available_in_source=True,
        source_details=dict(metallservis=terms, name="Сталь листовая Ст3"),
        product_url=None,
        quote_article=None,
        published_on=None,
    )
    conn = AsyncMock()
    result = MagicMock()
    result.mappings.return_value = [
        {**offer, **{"terms_" + key: val for key, val in fields.items()}}
    ]
    conn.execute.return_value = result
    [card] = await Catalog._offers(conn, detail["id"])
    row = await CurrentPrices(conn).current({**offer, **fields})
    listing = Catalog.display_price(detail, [row])
    return detail, card, listing


def _pages(detail, card, listing):
    drawer = web.templates.get_template("product_drawer.html").render(
        detail=detail,
        articles=[],
        supplier_groups=[dict(name="МЕТАЛЛСЕРВИС", offers=[card], history=[card])],
    )
    table = web.templates.get_template("catalog_row.html").module.catalog_row(listing, "")
    return html.fromstring(drawer), html.fromstring(str(table))


async def test_catalog_multiple_prices_are_never_collapsed_to_a_minimum():
    detail, card, listing = await _views(_terms())
    offer = OfferResult.model_validate(card).model_dump(mode="json")
    [item] = CatalogItem.model_validate(listing).model_dump(mode="json")["display_prices"]
    assert offer["quote"]["amount"] is item["amount"] is listing["price_from"] is None
    assert item["metallservis"]["variant"] == "2"
    assert offer["prices"] == item["prices"]
    assert [rate["amount"] for rate in item["prices"]] == ["55990", "58990", "59990"]
    assert len({rate["tariff_id"] for rate in item["prices"]}) == 3
    assert item["prices"][0]["basis"] == "listovojprokat.xls!D13, D15"
    for page in _pages(detail, card, listing):
        body = " ".join(page.text_content().split())
        assert "Сталь листовая Ст3" in body and "Толщина 2 мм" in body
        assert "Несколько цен" in body and "металлсервис:внутренний" not in body.lower()
        assert "за т с НДС" in body
        assert [node.text for node in page.xpath('//*[@class="catalog-amount"]')] == [
            "55 990,00 ₽",
            "58 990,00 ₽",
            "59 990,00 ₽",
        ]
        assert len(page.xpath("//a[@href=$url]", url=ARCHIVE)) == 3


@pytest.mark.parametrize("unit", ["т", "теор.т", "кг", "тыс.шт", "шт", "м", "м2", "км", "уп"])
async def test_unit_preserved_with_no_conversion_or_inferred_pack(unit):
    detail, card, listing = await _views(_terms(["517.01"], unit=unit))
    [item] = listing["display_prices"]
    assert card["quote"]["amount"] == item["amount"] == Decimal("517.01")
    assert item["quantity"] == (1000 if unit == "тыс.шт" else 1)
    assert item["metallservis"]["unit"] == unit
    for page in _pages(detail, card, listing):
        body = " ".join(page.text_content().split())
        assert body.count("517,01 ₽") == 1
        assert ("за 1 000 шт" if unit == "тыс.шт" else f"за {unit}") in body
        assert "В упаковке" not in body


async def test_no_price_untrusted_source_and_applicability_are_visible():
    terms = _terms(
        [],
        url="https://other.invalid/prices/metserv.zip",
        threshold_t="5",
        defective=True,
        check_size=True,
        label="<i>Вариант</i>",
    )
    terms["occurrences"] = [dict(address="А12", price_address="D12", price="0")]
    detail, card, listing = await _views(terms)
    assert card["quote"]["amount"] is None and not card["prices"]
    drawer, table = _pages(detail, card, listing)
    for page in drawer, table:
        body = " ".join(page.text_content().split())
        assert "Цена требует уточнения" in body and "0,00 ₽" not in body
        assert "Цена от 5 т одной позиции" in body
        assert "Некондиция" in body and "Проверьте размер" in body
        assert not page.xpath("//i|//a[contains(@href,'other.invalid')]")
    assert "D12 указана нулём" in drawer.text_content()


async def test_rearranged_rows_update_evidence_but_do_not_rewrite_old_versions():
    earlier = _terms(["199"])
    current = _terms(["199"], book_time="2026-12-30T06:00:00")
    current["occurrences"][0]["price_address"] = "D48"
    detail, card, listing = await _views(current, previous=earlier)
    for page in _pages(detail, card, listing):
        assert "D48" in page.text_content() and "D12" not in page.text_content()
        assert "30.12.2026 06:00:00" in page.text_content()
    reader = Catalog(MagicMock(), 1, 1, "UTC")
    reader.rows = AsyncMock(
        return_value=[
            dict(
                source_terms=earlier,
                source_kind="xlsx",
                currency="RUB",
                vat_mode="included",
                offer_id=card["id"],
            )
        ]
    )
    [past] = await reader.history(card["id"])
    assert past["quote"]["date"] == date(2026, 12, 28)
    assert past["quote"]["basis"].endswith("!D12")
    assert card["quote"]["tariff_id"] == past["quote"]["tariff_id"]


def test_search_uses_variant_of_active_moscow_source_and_excludes_internal_hash():
    stmt = Catalog.text_matches("Толщина 2 мм").compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    sql = str(stmt)
    assert "source_details ->> 'label'" in sql and "source_details ->> 'unit'" in sql
    assert "supplier_sources.adapter = 'metallservis'" in sql
    assert "supplier_offers.source_item_key NOT LIKE 'metallservis:" in sql


@pytest.mark.parametrize(("query", "size"), [("Ст3 н/обр 2 мм", "2"), ("Ст3 н/обр 2,5мм", "2.5")])
def test_search_matches_the_full_dimension_separately_from_the_name(query, size):
    params = metallservis_products(query).compile(dialect=postgresql.dialect()).params
    assert "%Ст3 н/обр%" in params.values()
    assert f"% {size} мм" in params.values() and f"{size} мм" in params.values()
    assert metallservis_products("Обычная сталь") is None


async def test_managed_source_protects_owner_and_disallows_parallel_or_manual_series():
    engine = MagicMock()
    reader = Catalog(engine, 1, 1, "UTC")
    conn = engine.begin.return_value.__aenter__.return_value
    conn.scalar = AsyncMock(return_value="metallservis")
    conn.execute = AsyncMock(return_value=MagicMock())
    supplier = uuid4()
    with pytest.raises(Conflict, match="один источник"):
        await reader.write_source(conn, supplier, "", SourceChange({}, None, None), "test")
    conn.execute.assert_not_awaited()
    result = conn.execute.return_value.mappings.return_value
    result.one_or_none.return_value = dict(inn=metallservis.INN, kpp=None)
    conn.scalar.side_effect = [None, None, None, uuid4()]
    with pytest.raises(Conflict, match="МЕТАЛЛСЕРВИС"):
        await reader.change_supplier({"kpp": None}, "test", supplier)
    source = dict(id=uuid4(), adapter="metallservis", revision=3, config={}, url=metallservis.BASE)
    result.one_or_none.return_value = source
    change = SourceChange(dict(url="https://other.invalid/"), source["id"], 3)
    with pytest.raises(Conflict, match="только расписание"):
        await reader.write_source(conn, supplier, "", change, "test")


async def test_single_workbook_cannot_replace_the_archive(tmp_path, monkeypatch):
    container = MagicMock()
    container.storage.staging.return_value = tmp_path / "upload.xls"
    container.catalog.get_source = AsyncMock(return_value=dict(adapter="metallservis"))
    monkeypatch.setattr(catalog_api, "actor", lambda request: "test")
    monkeypatch.setattr(catalog_api, "c", lambda request: container)
    with pytest.raises(HTTPException, match="МЕТАЛЛСЕРВИС") as error:
        await catalog_api.upload(None, uuid4(), SimpleNamespace(filename="upload.xls"))
    assert error.value.status_code == 422
    container.jobs.enqueue.assert_not_called()


def test_history_includes_every_tariff_without_requesting_the_archive(chromium):  # noqa: F811
    body = """<!doctype html><meta charset="utf-8">
      <script type="module" src="/static/actions.js"></script>
      <details data-history><summary>История цен</summary>
       <span data-history-offer="test"></span><div data-history-content></div>
      </details>"""
    requests = []

    def serve(route):
        url = urlsplit(route.request.url)
        assert url.hostname == "prices.test"
        if url.path == "/":
            return route.fulfill(body=body, content_type="text/html; charset=utf-8")
        if url.path.startswith("/static/"):
            return route.fulfill(path=web.WEB / url.path.lstrip("/"))
        requests.append(url.path)
        return route.fulfill(
            json=[
                dict(
                    source_terms=_terms(),
                    created_at="2026-12-28T07:00:00Z",
                    quote=dict(amount=None, label="Несколько цен", note="Толщина 2 мм · т"),
                    prices=[
                        dict(label="Цена с НДС", currency="RUB", amount=p)
                        for p in (55990, 58990, 59990)
                    ],
                )
            ]
        )

    page = chromium.new_page()
    try:
        page.route("**/*", serve)
        page.goto("http://prices.test/")
        page.get_by_text("История цен").click()
        history = page.locator("[data-history-content]")
        for text in ("55 990,00", "58 990,00", "59 990,00", "Толщина 2 мм"):
            expect(history).to_contain_text(text)
        assert requests == ["/api/v1/offers/test/history"]
    finally:
        page.close()
