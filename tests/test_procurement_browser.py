# tests/test_procurement_browser.py
"""Отображение потребности, единицы отгрузки и невозможности пересчёта без запросов к поставщикам."""

from urllib.parse import urlsplit

from playwright.sync_api import expect

from app.application.procurement import calculate
from app.presentation.web import NAV, WEB, templates
from tests.test_order_units import CTX, allocation
from tests.test_specification_browser import chromium  # noqa: F401


def test_order_units_on_screen(chromium):  # noqa: F811
    html = templates.get_template("procurement.html").render(
        title="Расчёт закупки",
        csrf="test",
        operator=True,
        mapper=False,
        nav=NAV,
        request={"url": {"path": "/procurement"}},
    )
    requests = []

    def serve(route):
        path = urlsplit(route.request.url).path
        if path == "/procurement":
            return route.fulfill(body=html, content_type="text/html; charset=utf-8")
        if path.startswith("/static/"):
            return route.fulfill(path=WEB / path.lstrip("/"))
        if path == "/api/v1/procurements":
            return route.fulfill(json={"id": "need"})
        if path.endswith("/match"):
            return route.fulfill(
                json={
                    "revision": 1,
                    "items": [
                        {
                            "candidates": [
                                dict(
                                    id="1",
                                    supplier_id="A",
                                    supplier_name="Завод",
                                    name="Трубка",
                                    price_with_vat="2293.60",
                                    currency="RUB",
                                    price_quantity="1",
                                    price_unit="коробка",
                                )
                            ]
                        }
                    ],
                }
            )
        if path.endswith("/allocations"):
            requests.append(route.request.post_data_json["items"][0])
            return route.fulfill(json={"revision": 1 + len(requests)})
        if path.endswith("/preview"):
            line = allocation("a", 53, excess_confirmed=requests[-1]["excess_confirmed"])
            if len(requests) == 2:
                line.update(source_terms={}, price_unit="кг", pack_quantity=None)
            return route.fulfill(json=calculate([line], {}, CTX))
        route.abort()

    page = chromium.new_page()
    try:
        page.route("**/*", serve)
        page.goto("http://procurement.test/procurement")
        for field, value in (
            ("external_need_id", "NEO-20"),
            ("name", "Трубка"),
            ("unit", "м"),
            ("quantity", "53"),
        ):
            page.locator(f"[data-need] [name={field}]").fill(value)
        page.get_by_text("Подобрать предложения", exact=True).click()
        page.get_by_label("Распределённое количество").fill("53")
        calculate_button = page.get_by_text("Рассчитать закупку", exact=True)
        calculate_button.click()
        view = page.locator("[data-preview-lines]")
        expect(view).to_contain_text(
            "Требуется 53 м · Заказать 2 коробки по 52 м · Получим 104 м · Излишек 51 м · Товар 4 587,20 ₽"
        )
        expect(view).to_contain_text("Тариф 2 293,60 ₽ за 1 коробку")
        expect(view).to_contain_text("Подтвердите излишек упаковки")
        page.get_by_label("Подтверждаю излишек").check()
        calculate_button.click()
        expect(view).to_contain_text("Количество заказа не определено")
        expect(view).to_contain_text("Товар — · Тариф 2 293,60 ₽ за 1 кг")
        expect(view).not_to_contain_text("null")
        assert requests[-1] == dict(candidate_id="1", quantity="53", excess_confirmed=True)
    finally:
        page.close()
