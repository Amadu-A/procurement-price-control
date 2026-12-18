# tests/test_kimi_cards.py
"""Проверки предложений и расчёта без сети, реальных поставщиков и платных вызовов."""

import asyncio
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from app.application.kimi_cards import verify
from app.application.source_ports import SourceAccessError
from app.domain.specification_offers import candidate
from app.domain.specification_online import now
from app.infrastructure.seller_pages import parse
from app.infrastructure.specification_web import guarded_request, load_page, public_link
from app.presentation.onec_contract import Offer

URL = "https://shop.example/bolt"
NAME = "Болт М20х80 ГОСТ 7798-70 8.8"
HIT = dict(
    url=URL,
    supplier="Магазин",
    product_name=NAME,
    price="223",
    unit="шт.",
    currency="RUB",
    relation="exact",
    differences=[],
)
ROW = dict(
    name=NAME, row_id="0", quantity="10", unit="шт.", brand="", article="", note="", automatic={}
)
JOB = dict(id=uuid4(), parameters={})


def page(text="223 ₽/шт.", name=NAME, url=URL):
    return parse(
        f'<main><h1>{name}</h1><p class="price">{text}</p><p class="stock">В наличии</p></main>',
        url,
        now(),
    )


def check(cards, offers=None, *, row=ROW, fresh=False):
    client = SimpleNamespace(page=AsyncMock(side_effect=cards))
    report = dict(metrics=Counter(), errors=[], pages=[])
    result = asyncio.run(verify(client, JOB, row, "Москва", offers or [HIT], report, fresh=fresh))
    return result, report, client.page.await_count


def test_missing_unit_is_not_a_different_unit():
    value = check([page("223 ₽")])[0][0]
    assert "не подтверждена единица" in value["reason"]
    assert value["raw_price"] == "223" and value["total"] is None
    assert not value["verified"] and not value["selectable"]
    other = check([page("223 ₽/кг")])[0][0]
    assert "не совпала" in other["reason"]


def test_unit_and_fresh_version():
    card = page()
    first = check([card])[0][0]
    assert first["verified"] and first["total"] == "2230.00"
    assert first["source_url"] == first["web_offer_url"] == URL
    assert first["product_id"] is first["product_card_url"] is None
    assert not first["order_allowed"] and first["requires_confirmation"]
    second = check([card], row=dict(ROW, row_id="1", quantity="7"))[0][0]
    assert second["total"] == "1561.00" and second["offer_id"] != first["offer_id"]
    other = page("224 ₽/шт.")
    unverified = check([other])[0][0]
    assert not unverified["verified"] and "224" in unverified["reason"]
    assert unverified["raw_price"] == "223" and unverified["total"] is None
    refreshed = check([other], [first["_kimi"]], fresh=True)[0][0]
    assert (
        refreshed["offer_id"] == first["offer_id"]
        and refreshed["offer_version_id"] != first["offer_version_id"]
    )
    assert refreshed["total"] == "2240.00"


@pytest.mark.parametrize(
    ("txt", "price", "unit"),
    [
        ("233,98 руб./кг", "233.98", "кг"),
        ("5 002 ₽ за упаковку 20 кг", "5002", "упак."),
        ("223–320 ₽/шт.", "223", "шт."),
        ("от 223 ₽/шт.", "223", "шт."),
        ("223 ₽/кг", "223", "шт."),
        ("223 ₽/шт. нет в наличии", "223", "шт."),
        ("цена по запросу", None, "шт."),
    ],
)
def test_unusable_terms(txt, price, unit):
    v = check([page(txt)], [dict(HIT, price=price, unit=unit)])[0][0]
    assert not v["verified"] and not v["selectable"] and v["reason"]
    assert v["raw_price"] == price and v["raw_unit"] == unit
    assert v["total"] is v["purchase_price"] is None


@pytest.mark.parametrize(
    ("name", "status"),
    [
        ("Болт М20х80 ГОСТ 7798-70 5.8", "conflict"),
        ("Болт М20х80 DIN 933 8.8", "insufficient"),
        ("Болт М20х90 ГОСТ 7798-70 8.8", "conflict"),
    ],
)
def test_check_seller_not_model_claim(name, status):
    v = check([page(name=name)])[0][0]
    assert not v["selectable"] and not v["total"] and v["match_status"] == status


def test_technical_uncertainty_allows_batch_only_for_display():
    from app.domain.specification_review import initial, present
    from tests.test_web_export import line

    option = check([page(name="Болт М20х80 DIN 933 8.8")])[0][0]
    state = initial() | {"online": {"0": {"choices": [option]}}}
    row = present(line(0) | dict(quantity="10"), state)
    assert row["unconfirmed"] and not row["selected_offer_id"]
    assert row["display_offer"]["total"] == "2230.00"
    assert not row["web_choices"][0]["total"] and not row["web_choices"][0]["verified"]


def test_table_coatings_and_limit():
    rows = []
    offers = []
    for i, coat in enumerate(["без покрытия", "белый цинк", "горячий цинк"]):
        name = f"{NAME} {coat}"
        rows.append(f"<tr><td>{name}</td><td>{223 + i} ₽/шт.</td></tr>")
        offers.append(dict(HIT, product_name=name, price=str(223 + i)))
    table = parse("<main><h1>Болты</h1><table>" + "".join(rows) + "</table></main>", URL, now())
    offers.append(dict(HIT, url=URL + "/other"))
    result, _, calls = check([table, SourceAccessError("Отказ", 403)], offers)
    assert calls == 2 and len({v["offer_id"] for v in result}) == 3
    assert {v["product_name"]: v["raw_price"] for v in result if v["verified"]} == {
        v["product_name"]: v["price"] for v in offers[:3]
    }
    duplicate = parse("<main><table>" + "".join(rows + rows) + "</table></main>", URL, now())
    v = check([duplicate], offers[:1])[0][0]
    assert not v["verified"] and not v["total"]


def test_limited_checks_and_failed_pages():
    hits = [dict(HIT, url=f"{URL}?v={n}") for n in range(6)]
    result, report, calls = check([SourceAccessError("Доступ запрещён", 403)] * 6, hits)
    assert calls == 6 and len(report["errors"]) == 6 and not result
    assert [p["url"] for p in report["pages"]] == [h["url"] for h in hits]
    assert all(p["unavailable"] and "403" in p["reason"] for p in report["pages"])
    result, report, _ = check([page(url=URL + "?v=2")], hits[:1])
    assert not result and "Перенаправление" in report["pages"][0]["reason"]
    assert check([SourceAccessError("Адрес назначения не является публичным")])[0] == []


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1/x",
        "http://[::1]/",
        "http://0x7f.1/",
        "http://169.254.169.254/",
        "https://metadata.google.internal/a",
        "https://user@shop.example/",
        "file:///tmp/x",
        URL + "?TOKEN=test",
        URL + "?return=https%3A%2F%2Fshop.example%2F%3Fapi_key%253Dtest",
    ],
)
def test_forbidden_links(url):
    with pytest.raises(SourceAccessError):
        public_link(url)


def test_anonymous_request_and_significant_params():
    assert public_link(URL + "?v=1&utm_source=test") == URL + "?v=1"
    assert public_link(URL + "?v=1") != public_link(URL + "?v=2")
    assert public_link("https://пример.рф/a") == "https://xn--e1afmkfd.xn--p1ai/a"
    request = httpx.Request(
        "GET", URL, headers={"Authorization": "fake", "Cookie": "fake", "X-API-Key": "fake"}
    )
    guarded_request(request)
    assert not {"authorization", "cookie", "x-api-key"}.intersection(request.headers)


def test_confirmed_analogue_and_different_coating():
    analogue = check([page()], row=dict(ROW, article="ABC-12"))[0][0]
    assert analogue["verified"] and analogue["relation"] == "analogue"
    assert analogue["status"] == "reference" and not analogue["order_allowed"]
    mismatch = check(
        [page(name=NAME + " без покрытия")], row=dict(ROW, name=NAME + " горячий цинк")
    )[0][0]
    assert mismatch["match_status"] == "conflict" and not mismatch["total"]


@pytest.mark.parametrize(
    ("txt", "expected"),
    [
        ("223 ₽/шт. минимальная партия — 25 шт.", "5575.00"),
        ("223 ₽/шт. кратность — 6 шт.", "2676.00"),
        ("223 ₽/шт. от 20 шт.", None),
        ("223 ₽/шт. от 5 шт.", "2230.00"),
    ],
)
def test_quantity_terms(txt, expected):
    result = check([page(txt)])[0][0]
    assert result["total"] == expected


def test_marketplace_old_price_and_seller_binding():
    body = f"""
    <html><script type="application/ld+json">
    {{"@type":"Product","name":"{NAME}","offers":{{"@type":"Offer","price":"223.00","priceCurrency":"RUB",
       "availability":"https://schema.org/InStock","unitCode":"H87","seller":{{"name":"Продавец"}}}}}}
    </script><main>
    <div class="old-price">260 ₽/шт.</div><div class="price">223 ₽/шт.</div>
    <div class="price" hidden>210 ₽/шт.</div></main></html>
    """
    card = parse(body, URL, now())
    confirmed = check([card])[0][0]
    assert confirmed["verified"] and confirmed["supplier_name"] == "Продавец"
    changed = parse(body.replace("223 ₽/шт.", "230 ₽/шт."), URL, now())
    v = check([changed])[0][0]
    assert not v["verified"] and "расходятся" in v["reason"]


@pytest.mark.parametrize(
    "changes",
    [
        dict(vat="без НДС"),
        dict(price_kind="от"),
        dict(price_kind="оптовая"),
        dict(evidence="223–250 руб./шт."),
        dict(pack_quantity="20", pack_unit="кг"),
        dict(min_quantity="30"),
        dict(availability="нет в наличии"),
    ],
)
def test_conflicting_model_terms(changes):
    v = check([page("223 ₽/шт. с НДС")], [dict(HIT, **changes)])[0][0]
    assert not v["verified"] and v["total"] is None


def test_each_request_anonymous_and_no_redirects_to_private_network(monkeypatch):
    paths = []

    def handler(request):
        assert request.url.host == "shop.example"
        assert not {"authorization", "cookie", "x-api-key"}.intersection(request.headers)
        paths.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(404, headers={"Set-Cookie": "session=guest; Path=/"})
        if request.url.path == "/bolt":
            return httpx.Response(302, headers={"location": "/variant"})
        return httpx.Response(302, headers={"location": "http://127.0.0.1/admin"})

    monkeypatch.setattr(
        "app.infrastructure.specification_web.PinnedTransport", lambda: httpx.MockTransport(handler)
    )
    config = SimpleNamespace(spec_web_timeout=2, spec_web_max_bytes=2048)
    with pytest.raises(SourceAccessError, match="не разрешён"):
        load_page(URL, config)
    assert paths == ["/robots.txt", "/bolt", "/variant"]


def test_dns_rejects_mixed_public_and_internal_addresses(monkeypatch):
    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda *a, **kw: [(0, 0, 0, "", ("8.8.8.8", 443)), (0, 0, 0, "", ("192.168.10.1", 443))],
    )
    config = SimpleNamespace(spec_web_timeout=2, spec_web_max_bytes=2048)
    with pytest.raises(SourceAccessError, match="не является публичным"):
        load_page(URL, config)


def test_other_brand_only_if_technically_suitable_and_permitted():
    card = dict(page(), brand="B")
    row = dict(ROW, brand="A")
    v = check([card], row=row)[0][0]
    assert v["relation"] == "analogue" and v["verified"] and v["status"] == "reference"
    assert not check([card], row=dict(row, note="без замены"))[0][0]["verified"]
    assert not check([dict(card, name=NAME[:-3] + "5.8")], row=row)[0][0]["verified"]


@pytest.mark.parametrize(("txt", "expected"), [("223 ₽/шт.", "223.00"), ("Цена по запросу", None)])
def test_public_projection(txt, expected):
    value = check([page(txt)])[0][0]
    projected = candidate(value, {"Quantity": "10", "Units": "шт."})
    assert "_kimi" not in projected
    external = Offer.model_validate(projected)
    assert external.source_unit_price == expected and external.raw_price == "223"
    assert external.web_offer_url == URL
    assert external.product_id is external.product_card_url is external.offer_url is None
    assert external.selectable == (expected is not None)


def test_price_only_on_direct_page_and_ambiguous_offers():
    hit = dict(url=URL, price=None, supplier=None)
    value = check([page()], [hit])[0][0]
    assert value["verified"] and value["total"] == "2230.00"
    assert value["product_name"] == NAME and not value["supplier_name"]
    assert value["raw_price"] == "223" and value["raw_unit"] == "шт."
    card = page()
    card["tariffs"].append(dict(card["tariffs"][0], amount="190"))
    v = check([card], [hit])[0][0]
    assert not v["verified"] and not v["total"] and "однозначно" in v["reason"]
    rejected = check([page("245 ₽/кг")], [hit])[0][0]
    assert rejected["raw_unit"] == "кг" and rejected["raw_price"] == "245"
    assert not rejected["total"] and not rejected["selectable"]
    other = check([page("242 ₽/шт.")], [dict(hit, price="210")])[0][0]
    assert "210" in other["reason"] and "242" in other["reason"] and not other["verified"]


def test_store_product_properties_and_non_significant_price_zeros():
    card = parse(
        '<script type="application/ld+json">[{"@type":"Store","name":"Метизы"},'
        '{"@type":"Product","name":"' + NAME + '","offers":{"price":"223.00000000",'
        '"priceCurrency":"RUB","availability":"https://schema.org/InStock"}}]</script>'
        "<main><ul><li><div><span>Единицы измерения</span></div><div>шт</div></li></ul>"
        '<p class="price">223 руб. Уточнить наличие</p></main>',
        URL,
        now(),
    )
    v = check([card], [dict(url=URL)])[0][0]
    assert v["verified"] and v["supplier_name"] == "Метизы"
    assert v["raw_unit"] == "шт." and v["total"] == "2230.00"
    assert not v["availability"] and v["status"] == "reference" and not v["order_allowed"]
    from app.infrastructure.seller_pages import decimal_text

    assert decimal_text("0.12345600") == "0.123456"
    assert decimal_text("0.12345670") is None


@pytest.mark.parametrize(
    ("form", "ok"),
    [
        (
            '<form><span class="price">223 ₽</span>{input}<div>Доставка от 300 руб.</div></form>',
            True,
        ),
        ('<form><span class="price">223 ₽/кг</span>{input}</form>', False),
        ('<span class="price">223 ₽</span><form>{input}</form>', False),
        ('<span class="price">223 ₽</span><p class="stock">В наличии 10 шт.</p>', False),
        ('<form><span class="price">223 ₽</span>{input}{input}</form>', False),
    ],
)
def test_seller_quantity_is_bound_to_singular_product_price(form, ok):
    field = '<input name="quantity" type="number" step="1" min="1"><div>шт.</div>'
    card = parse(f"<main><h1>{NAME}</h1>{form.format(input=field)}</main>", URL, now())
    v = check([card], [dict(url=URL)])[0][0]
    assert v["verified"] is ok
    assert v["total"] == ("2230.00" if ok else None)


def test_different_tariffs_keep_both_units_and_search_basis():
    hit = dict(HIT, price="300", search_basis="100")
    v = check([page("223 ₽/кг · Для юрлиц · Розница 290 ₽")], [hit])[0][0]
    assert v["raw_price"] == "300" and v["raw_unit"] == "100 шт."
    assert not v["verified"] and not v["total"] and not v["selectable"]
    assert v["raw_tariff"]["unit"] == "кг"
    assert any("223 RUB / кг" in w for w in v["warnings"])
    assert any("290" in w for w in v["warnings"])


@pytest.mark.parametrize("suffix", [".PDF?part=2#page=1", "%2epDf", ".docx", ".XLSX?q=1"])
def test_document_excluded_before_fetch_even_in_cached_hits(suffix):
    results, report, calls = check([], [dict(HIT, url=URL + suffix)])
    assert not calls and not results
    (entry,) = report["pages"]
    assert entry["decision"] == "excluded" and entry["row_id"] == ROW["row_id"]
    assert "Документ" in entry["reason"] and entry["url"] == URL + suffix


@pytest.mark.parametrize("kind", ["redirect", "mime", "signature"])
def test_non_html_after_allowed_redirects(kind, monkeypatch):
    paths = []

    def handler(request):
        paths.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if kind == "redirect":
            return httpx.Response(302, headers={"Location": "/guide.PdF?id=2#page=1"})
        return httpx.Response(
            200,
            headers={"Content-Type": "application/pdf" if kind == "mime" else "text/html"},
            content=b"   %PDF-1.6\n<main><h1>Product</h1></main>",
        )

    monkeypatch.setattr(
        "app.infrastructure.specification_web.PinnedTransport", lambda: httpx.MockTransport(handler)
    )
    config = SimpleNamespace(spec_web_timeout=2, spec_web_max_bytes=2048)
    with pytest.raises(SourceAccessError, match="Документ|не является HTML"):
        load_page(URL, config)
    assert paths == ["/robots.txt", "/bolt"]


def test_catalog_path_and_menu_limit_after_all_exclusions():
    links = [f"{URL}/catalog/{i}" for i in range(10)]
    cards = [
        page("12 ₽/шт.", name="Инструкция по эксплуатации", url=links[0]),
        page("40 ₽/шт.", name="Настольная лампа", url=links[1]),
        dict(page(url=links[2]), listing=True),
        dict(page(url=links[3]), non_product="Сайт требует дополнительной проверки"),
        *[
            page(f"{price} ₽/шт.", url=link)
            for price, link in zip((250, 210, 220, 140, 180, 240), links[4:], strict=True)
        ],
    ]
    results, report, calls = check(cards, [dict(url=u) for u in links])
    assert calls == 10 and len(report["pages"]) == 10
    assert [v["total"] for v in results] == ["1400.00", "1800.00", "2100.00", "2200.00", "2400.00"]
    assert all(p["decision"] == "excluded" for p in report["pages"][:4])
    assert report["pages"][4]["decision"] == "rank_limit"
    assert [p["menu_rank"] for p in report["pages"][5:]] == [3, 4, 1, 2, 5]
