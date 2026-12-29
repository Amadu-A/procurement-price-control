# tests/test_ldrf_prices.py
"""ЛД в каталоге, бюджете, плане закупки и выгрузке одного результата."""

import json
from datetime import UTC, datetime
from decimal import Decimal as D
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from lxml import html
from openpyxl import load_workbook
from playwright.sync_api import expect

from app.application.specification_pricing import SpecificationPricing
from app.application.specification_refresh import channel
from app.domain.catalog import json_value
from app.domain.pricing import estimate
from app.domain.specification_onec import compact, enrich
from app.domain.specification_prices import choose_price
from app.domain.specification_recalculation import propose, recalculate
from app.domain.specification_review import (
    EMPTY,
    InvalidSelection,
    initial,
    make_registry,
    merge_document,
)
from app.domain.specification_variants import compare
from app.infrastructure.database.catalog import Catalog, price_options, quote
from app.infrastructure.specification_io import SpecificationDocuments, export
from app.infrastructure.storage import Storage
from app.presentation import web
from tests.test_specification_browser import chromium  # noqa: F401
from tests.test_specification_commercial import CONTEXT, line, rule, seller
from tests.test_specification_pricing import query

SAMPLE = {"personal": "108007.90", "moc": "137464.60", "retail": "196378.00"}
RECEIVED = datetime(2026, 12, 28, 8, 15, tzinfo=UTC)


def offer(selected="personal", *, confirmed=False):
    terms = dict(
        ldrf=True,
        unconfirmed_price_unit=not confirmed,
        selected=selected,
        prices=[
            dict(priceType=key, price=value)
            for key, value in reversed(SAMPLE.items())
            if selected and list(SAMPLE).index(key) >= list(SAMPLE).index(selected)
        ],
        warehouseStocks=[
            dict(warehouseId=1, warehouseName="Челябинск", availableQuantity="12"),
            dict(warehouseId=2, warehouseName="Москва", availableQuantity="15"),
        ],
    )
    return seller(
        "ЛД",
        product_id="a",
        original_name="Кран DN 20",
        source_id="ldrf",
        source_adapter="ldrf",
        source_kind="xlsx",
        can_refresh=True,
        catalog_seen=RECEIVED,
        supplier_article="A-20",
        source_terms=terms,
        price_unit="шт." if confirmed else None,
        price_quantity=D(1) if confirmed else None,
        price_date=None,
        vat_mode="unknown",
        discount_included=True if selected == "personal" else None,
        listed_price=D(SAMPLE[selected]) if selected else None,
        price_status="numeric" if selected else "on_request",
        retail_price=None,
        wholesale_price=None,
        price_without_vat=None,
        price_with_vat=None,
    )


def drawer(item):
    summary = Catalog.display_price({"id": "p", "name": item["original_name"]}, [item])
    view = dict(
        id="item",
        source_kind="xlsx",
        source_name="Прайс и остатки ЛД",
        supplier_website="https://лд.рф/",
        catalog_received_at=RECEIVED,
        catalog_seen=RECEIVED,
        terms_vat_rate=None,
        terms_lead_time_days=None,
        terms_pack_quantity=None,
        **{"terms_" + k: v for k, v in item.items()},
    )
    view.update(quote=quote(view, "terms_"), prices=price_options(view, "terms_"))
    return web.templates.get_template("product_drawer.html").render(
        detail=summary | {"attributes": {}},
        supplier_groups=[dict(name="ЛД", offers=[view], history=[view])],
        articles=[],
        operator=True,
        visible=True,
        summary=summary,
    )


def test_catalog_facts_and_warehouse_escaping():
    item = offer()
    assert channel(item, CONTEXT) is None
    assert [p["amount"] for p in price_options(item)] == [D(v) for v in SAMPLE.values()]
    summary = Catalog.display_price({"id": "p", "name": item["original_name"]}, [item])
    assert summary["price_from"] is None
    assert summary["display_prices"][0]["unconfirmed_price_unit"]
    item["source_terms"]["warehouseStocks"].append(
        dict(warehouseId=3, warehouseName="<Склад>", availableQuantity="0.0123456789")
    )
    page = drawer(item)
    tree = html.fromstring(page)
    text = " ".join(tree.text_content().split())
    for label in (
        "Персональная цена",
        "108 007,90 ₽",
        "МОЦ · ориентир",
        "137 464,60 ₽",
        "РРЦ · ориентир",
        "196 378,00 ₽",
        "Челябинск",
        "Москва",
        "0,0123456789",
        "НДС не указан",
        "Сравнение и пересчёт недоступны",
        "28.12.2026 11:15 МСК",
        "Дата не указана",
        "Прайс и остатки ЛД",
    ):
        assert label in text
    assert "&lt;Склад&gt;" in page and "Обновлено" not in text and "шт." not in text
    assert tree.xpath("//a[contains(text(),'Сайт поставщика')]/@href") == ["https://лд.рф/"]
    assert not tree.xpath("//*[@data-refresh-offer]")


def test_no_fallback_to_old_tariff_or_agreement():
    item = offer(None)
    item["source_terms"]["prices"] = [
        dict(priceType="personal", price="-1"),
        dict(priceType="moc", price="0"),
        dict(priceType="retail", price=None),
    ]
    item.update(listed_price=D(50), retail_price=D(75))
    assert not price_options(item) and quote(item)["label"] == "По запросу"
    fixed = rule(discount_type="fixed_price", agreement_date=CONTEXT["date"])
    assert choose_price(line(), [item], {"ЛД": [fixed]}, CONTEXT) is None
    assert estimate(D(1), "шт.", item, CONTEXT, [])["source_price"] is None


def test_personal_tariff_and_stock_per_warehouse():
    item = offer(confirmed=True)
    item["source_terms"]["prices"][0]["price"] = "75.00"
    assert quote(item)["amount"] == D("108007.90")
    fixed = rule(discount_type="fixed_price", agreement_date=CONTEXT["date"])
    result = choose_price(line("15"), [item], {"ЛД": [fixed, rule()]}, CONTEXT)
    assert D(result["total"]) == D("108007.90") * 15
    assert not result["discount_rule_ids"] and result["discount_percent"] is None
    assert result["price_date"] is None and result["is_estimated"]
    reasons = []
    assert choose_price(line("20"), [item], {}, CONTEXT, reasons=reasons) is None
    assert "склад" in reasons[0]
    assert estimate(D(20), "шт.", item, CONTEXT, [])["goods_total"] is None
    item["source_terms"]["warehouseStocks"].pop()
    assert choose_price(line("15"), [item], {}, CONTEXT) is None
    item["source_terms"]["warehouseStocks"].clear()
    assert choose_price(line(), [item], {}, CONTEXT) is None


def document(item, *, budget=True):
    p = {
        **EMPTY,
        "status": "no_price",
        "reason": "Нет подтверждённой стоимости",
        "match_status": "exact",
        "warnings": [],
        "estimation_reasons": [],
        "discount_rule_ids": [],
    }
    data = dict(Caption=item["original_name"], Quantity=2, Units="шт.", pricing=p)
    check = dict(id=item["offer_id"], accepted=True, match_status="exact", found_by=["Article"])
    compare(
        query(data["Caption"]),
        data,
        p,
        [("a", check)],
        {"a": [item]},
        [item],
        {},
        CONTEXT | {"budget": budget},
        "https://example.org",
    )
    return dict(items=[data], pricing_summary=dict(currency="RUB", budget=budget))


@pytest.mark.parametrize(("key", "label"), [("moc", "МОЦ"), ("retail", "РРЦ")])
def test_only_reference_for_public_tariffs(key, label):
    item = offer(key, confirmed=True)
    assert quote(item)["label"] == label + " · ориентир"
    assert choose_price(line(), [item], {}, CONTEXT) is None
    assert estimate(D(2), "шт.", item, CONTEXT, [])["goods_total"] is None
    assert document(item, budget=False)["items"][0]["pricing"]["total"] is None
    price = document(item)["items"][0]["pricing"]
    assert price["pricing_eligibility"] == "reference_only" and not price["order_allowed"]
    assert price["status"] == "reference" and D(price["total"]) == D(SAMPLE[key]) * 2
    assert label in price["source_description"]
    no_unit = document(offer(key))["items"][0]["pricing"]
    assert no_unit["total"] is None
    assert label in no_unit["variants"][0]["calculation_error"]


def test_unknown_unit_in_excel_onec_and_withdrawal(tmp_path):
    item = offer()
    assert estimate(D(2), "шт.", item, CONTEXT, [])["goods_total"] is None
    doc = document(item)
    rows = make_registry(doc, [2])
    state = initial()
    result = merge_document(doc, rows, state)
    public = compact(enrich(result))["items"][0]["pricing"]
    [candidate] = public["offers"]
    assert not candidate["order_allowed"] and candidate["requires_confirmation"]
    assert "единицу" in candidate["calculation_error"]
    assert candidate["raw_price"] == "108007.90" and candidate["raw_unit"] is None
    assert candidate["purchase_price"] is public["total"] is None
    target = tmp_path / "result.xlsx"
    export(tmp_path / "input.json", result, [2], target)
    book = load_workbook(target)
    assert book.active["I2"].value is None and book.active["L2"].value is None
    assert "единицу" in book.active["I2"].comment.text
    book.close()
    payload = dict(action="select", row_id="0", offer_id=item["offer_id"])
    draft, _ = propose(rows, state, payload)
    with pytest.raises(InvalidSelection, match="больше не доступен"):
        recalculate(rows, state, draft, payload, {}, {}, CONTEXT)


def test_approval_rechecks_source_version_unit_and_warehouse():
    item = offer(confirmed=True)
    rows = make_registry(document(item), [2])
    state = initial()
    request = dict(action="select", row_id="0", offer_id=item["offer_id"])
    chosen, _ = propose(rows, state, request)
    recalculate(rows, state, chosen, request, {"a": [item]}, {}, CONTEXT)
    assert chosen["updates"]["0"]["price"]["total"] == "216015.80"
    approval = dict(action="approve")
    peer = seller("ЛД ПРАЙД", product_id="a", supplier_article="A-20")
    with pytest.raises(InvalidSelection, match="больше не доступен"):
        recalculate(
            rows, chosen, propose(rows, chosen, approval)[0], approval, {"a": [peer]}, {}, CONTEXT
        )
    for changed in (offer(), offer(confirmed=True)):
        changed["offer_version_id"] = "new"
        changed["source_terms"]["warehouseStocks"] = [
            dict(warehouseId=1, warehouseName="Челябинск", availableQuantity="1")
        ]
        draft, _ = propose(rows, chosen, approval)
        _, deltas = recalculate(rows, chosen, draft, approval, {"a": [peer, changed]}, {}, CONTEXT)
        assert deltas[0]["fields"]["total"] == ["216015.80", None]
        price = draft["updates"]["0"]["price"]
        assert not price["order_allowed"] and price["requires_confirmation"]
        assert ("склад" if changed["price_unit"] else "единицу") in price["calculation_error"]
    assert chosen["updates"]["0"]["price"]["total"] == "216015.80"


async def test_resume_from_checkpoint_reads_current_offers_only(tmp_path, settings, monkeypatch):
    """Старый выбор по артикулу переживает рестарт, но цена снятого предложения не возвращается."""
    from app.infrastructure.sources import ldrf_http

    def forbidden(*args, **kwargs):
        pytest.fail("Подбор обратился за полным прайсом ЛД")

    monkeypatch.setattr(ldrf_http, "fetch", forbidden)
    item = offer(confirmed=True)
    docs = SpecificationDocuments(Storage(tmp_path), settings)
    ident = uuid4()
    source = dict(Caption=item["original_name"], Quantity=2, Units="шт.", Article="A-20")
    await docs.prepare(ident, "test.json", json.dumps(dict(items=[source])).encode())
    catalog, jobs = AsyncMock(), AsyncMock()
    peer = seller("ЛД ПРАЙД", product_id="a", supplier_article="A-20")
    catalog.commercial.side_effect = [({"a": [item]}, {}), ({"a": [peer]}, {})]
    catalog.export_products.return_value = {}
    service = SpecificationPricing(docs, catalog, None, None, jobs, settings)
    service.exact = AsyncMock(return_value={"0": ["a", "article", None, [item["offer_id"]]]})
    job = dict(
        actor="1c",
        id=ident,
        filename="test.json",
        parameters=dict(
            articles=True,
            names=False,
            refresh=True,
            budget=True,
            comparison_currency="RUB",
            tax_comparison_mode="estimate",
        ),
    )
    await docs.save_checkpoint(job, {"supplier_checks": {"old": {"price": "123"}}})
    for visible in (True, False):
        lease = uuid4()
        await service.execute(dict(job, lease_token=lease))
        path = docs.folder(ident) / str(lease)
        result = compact(json.loads((path / "result.json").read_text(encoding="utf-8")))
        price = result["items"][0]["pricing"]
        assert price["offer_id"] == (item["offer_id"] if visible else None)
        assert bool(price["offers"]) == visible
        book = load_workbook(path / "result.xlsx")
        assert book.active["L2"].value == (216015.8 if visible else None)
        book.close()
    service.exact.assert_awaited_once()
    assert catalog.commercial.await_count == 2
    jobs.enqueue.assert_not_awaited()


def test_history_reads_only_local_version_in_browser(chromium):  # noqa: F811
    requests = []
    item = offer()
    body = '<script type="module" src="/static/actions.js"></script>' + drawer(item)
    history = "/api/v1/offers/item/history"

    def serve(route):
        url = urlsplit(route.request.url)
        assert url.hostname == "prices.test"
        if url.path == "/":
            return route.fulfill(body=body, content_type="text/html; charset=utf-8")
        if url.path.startswith("/static/"):
            return route.fulfill(path=web.WEB / url.path.lstrip("/"))
        requests.append((route.request.method, url.path))
        assert url.path == history
        row = dict(item, quote=quote(item), prices=price_options(item))
        return route.fulfill(json=[json_value(row)])

    page = chromium.new_page()
    try:
        page.route("**/*", serve)
        page.goto("http://prices.test/")
        page.get_by_text("История цен").click()
        details = page.locator("[data-history-content]")
        for value in ("Персональная цена", "МОЦ", "РРЦ", "Челябинск — 12", "Москва — 15"):
            expect(details).to_contain_text(value)
        assert requests == [("GET", history)]
    finally:
        page.close()
