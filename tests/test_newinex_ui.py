# tests/test_newinex_ui.py
"""Выдача и карточка NEWINEX на данных синтетической книги, история и даты файлов."""

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from lxml import html
from playwright.sync_api import expect
from sqlalchemy.dialects import postgresql

from app.infrastructure.database.catalog import Catalog, CurrentPrices, undated_price
from app.infrastructure.database.imports import price_record
from app.infrastructure.database.schema import price_lists
from app.infrastructure.sources.newinex import NewinexParser
from app.presentation import web
from app.presentation.responses import CatalogItem, OfferResult, OfferVersion
from tests.newinex_books import dump, workbook
from tests.test_specification_browser import chromium  # noqa: F401

SEEN = datetime(2026, 12, 30, 8, 15, tzinfo=UTC)
STARTER = "SRM-B-0,75"


@pytest.fixture
def imported(settings, tmp_path):
    def read(book, filename="price_19112026.xlsx", currency="RUB"):
        path = tmp_path / filename
        path.write_bytes(dump(book))
        config = dict(original_filename=filename, commercial={"currency": currency})
        doc = NewinexParser(settings).parse_configured(path, config, lambda *_: None)
        return {r["values"]["article"]: r for r in doc.rows}, doc.counts

    return read


def version(row):
    data = price_record(row["values"], "price_list")
    return dict(data, source_terms=row["raw"]["source_terms"])


async def views(row, previous=None):
    detail = dict(id=uuid4(), name="Общая карточка", mpn=None, unit="шт", attributes={})
    values = row["values"]
    fields = version(previous or row)
    offer = dict(
        id=uuid4(),
        product_id=detail["id"],
        supplier_id=uuid4(),
        supplier_name="Ньюинекс",
        supplier_article=values["article"],
        source_id=uuid4(),
        source_name="Прайс NEWINEX",
        source_kind="xlsx",
        original_name=values["name"],
        is_available_in_source=True,
        source_details=row["source_details"],
        product_url=None,
        price_date=None,
        catalog_seen=SEEN,
        catalog_received_at=SEEN,
    )
    conn = AsyncMock()
    result = MagicMock()
    result.mappings.return_value = [
        {**offer, **{"terms_" + key: val for key, val in fields.items()}}
    ]
    conn.execute.return_value = result
    [card] = await Catalog._offers(conn, detail["id"])
    current = await CurrentPrices(conn).current({**offer, **fields})
    listing = Catalog.display_price(detail, [current])
    drawer = web.templates.get_template("product_drawer.html").render(
        detail=detail,
        articles=[],
        supplier_groups=[dict(name=offer["supplier_name"], offers=[card], history=[card])],
    )
    table = web.templates.get_template("catalog_row.html").module.catalog_row(listing, "")
    return (
        OfferResult.model_validate(card).model_dump(mode="json"),
        CatalogItem.model_validate(listing).model_dump(mode="json"),
        " ".join(" ".join(html.fromstring(drawer).itertext()).split()),
        " ".join(html.fromstring(str(table)).text_content().split()),
    )


@pytest.mark.parametrize(
    ("code", "kind", "field", "price", "oem"),
    [
        (STARTER, "Прайс", "listed_price", "12 343,00", "9 257,25"),
        ("DST-1.5-KS-IP65", "РРЦ", "retail_price", "24 107,59", "18 080,69"),
    ],
)
async def test_newinex_two_amounts_one_available_price(imported, code, kind, field, price, oem):
    rows, _ = imported(workbook())
    row = rows[code]
    card, listing, drawer, table = await views(row)
    [selected] = card["prices"]
    assert selected == card["quote"] and selected["field"] == field
    assert selected["date"] is card["price_date"] is None
    assert card["terms_source_terms"]["oem_confirmed"] is False
    assert listing["price_from"] is None
    [item] = listing["display_prices"]
    assert item["field"] == field and item["label"] == kind
    assert item["amount"] == selected["amount"]
    for text in drawer, table:
        assert "Общая карточка" in text and row["values"]["name"] in text
    assert f"{kind} {price} ₽/шт." in drawer and f"OEM {oem} ₽/шт." in drawer
    assert "Условия применения не подтверждены" in drawer
    assert "Дата файла 19.11.2026" in drawer and "НДС не указан" in drawer
    assert "Получено" in drawer and "30.12.2026" in drawer
    assert "Дата прайса" not in drawer and "Скидка в цене" not in drawer
    assert "OEM" not in table and oem not in table


async def test_missing_oem_or_main_price_never_substituted(imported):
    book = workbook()
    book["УПП SRM-B-XX"]["F5"] = None
    book["УПП SRM-B-XX"]["E6"] = None
    rows, _ = imported(book, "price_2026.xlsx", None)
    card, _, drawer, _ = await views(rows[STARTER])
    assert card["quote"]["amount"] and "OEM не указана" in drawer
    assert "Год файла 2026" in drawer and "Дата файла" not in drawer and "₽" not in drawer
    card, listing, drawer, _ = await views(rows["SRM-B-18,5"])
    assert card["quote"]["amount"] is listing["price_from"] is None and not card["prices"]
    assert "OEM 5 123,00" in drawer and "Цена не указана" in drawer


async def test_current_offer_facts_and_coordinates_are_not_history(imported):
    book = workbook()
    earlier, _ = imported(book)
    book["ЭМС фильтры"]["B8"] = "на складе"
    latest, _ = imported(book, "price_01122026.xlsx")
    code = "NFI-0450-0,4S 450A"
    card, _, drawer, _ = await views(latest[code], earlier[code])
    assert "Дата файла 01.12.2026" in drawer and "19.11.2026" not in drawer
    assert "на складе" in drawer and "под заказ" not in drawer
    assert "Номинальный ток 450 А" in drawer and "C8 — 420 А" in drawer
    assert "Мощность двигателя, Вт · D8 220 · единица требует подтверждения" in drawer
    assert card["terms_source_terms"]["current_conflict"]["confirmed"]
    reader = Catalog(MagicMock(), 1, 1, "UTC")
    reader.rows = AsyncMock(
        return_value=[
            dict(
                version(earlier[code]),
                id=uuid4(),
                offer_id=card["id"],
                created_at=SEEN,
                source_kind="xlsx",
            )
        ]
    )
    [past] = await reader.history(card["id"])
    history = OfferVersion.model_validate(past).model_dump(mode="json")
    assert history["source_terms"]["stock_status"] == "под заказ"
    assert history["source_terms"]["file_date"] == "2026-11-19"
    assert Decimal(history["quote"]["amount"]) == Decimal(card["quote"]["amount"])


def test_search_by_active_facts_without_unverified_values():
    sql = str(
        Catalog.text_matches("NEWINEX Индуктивность 0,087 мГн").compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert (
        "newinex_xlsx" in sql and "jsonb_array_elements" in sql and "newinex_current.params" in sql
    )
    assert "индуктивность 0.087 мгн" in sql and "current_version_id IS NOT NULL" in sql
    assert "unverified_power" not in sql and "current_conflict" not in sql


def test_received_at_is_not_the_effective_date_for_newinex():
    sql = str(
        undated_price(price_lists).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "newinex_xlsx" in sql and "price_lists.price_date IS NULL" in sql


def test_file_date_in_job_and_price_history(imported, chromium):  # noqa: F811
    rows, progress = imported(workbook())
    job = dict(status="succeeded", actor="operator", created_at=SEEN, progress=progress)
    prices = web.templates.get_template("prices.html").render(
        request={"url": {"path": "/prices"}}, jobs=[job], supplier_timezone="Europe/Moscow"
    )
    assert "Дата файла 19.11.2026" in prices
    files = [
        dict(filename="price_19112026.xlsx", newinex_file_date=progress["newinex_file_date"]),
        dict(filename="price_2026.xlsx", newinex_file_year=2026),
    ]
    supplier = dict(id=uuid4(), name="Ньюинекс", offer_count=len(rows), files=files)
    suppliers = web.templates.get_template("suppliers.html").render(
        request={"url": {"path": "/suppliers"}}, connections={}, rows=[supplier]
    )
    assert "price_19112026.xlsx · Дата файла 19.11.2026" in suppliers
    assert "price_2026.xlsx · Год файла 2026" in suppliers
    body = """<!doctype html><meta charset="utf-8">
      <script type="module" src="/static/actions.js"></script>
      <details data-history><summary>История цен</summary>
       <span data-history-offer="test"></span><div data-history-content></div>
      </details>"""

    def serve(route):
        url = urlsplit(route.request.url)
        assert url.hostname == "prices.test"
        if url.path == "/":
            return route.fulfill(body=body, content_type="text/html; charset=utf-8")
        if url.path.startswith("/static/"):
            return route.fulfill(path=web.WEB / url.path.lstrip("/"))
        assert url.path == "/api/v1/offers/test/history"
        return route.fulfill(
            json=[
                dict(
                    source_terms=rows[STARTER]["raw"]["source_terms"],
                    created_at=SEEN.isoformat(),
                    quote=dict(amount="12343.00", label="Прайс", currency="RUB"),
                )
            ]
        )

    page = chromium.new_page()
    try:
        page.route("**/*", serve)
        page.goto("http://prices.test/")
        page.get_by_text("История цен").click()
        history = page.locator("[data-history-content]")
        for text in ("12 343,00 ₽", "OEM 9 257,25 ₽", "Дата файла 19.11.2026"):
            expect(history).to_contain_text(text)
    finally:
        page.close()
