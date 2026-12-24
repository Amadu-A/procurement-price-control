# tests/test_vi_openapi.py
"""Контракт двух методов OpenAPI и безопасный разбор реальной структуры YML."""

import io
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import httpx
import pytest
from pydantic import SecretStr

from app.application.source_ports import SourceAccessError, SourceDownload, SourceFormatError
from app.application.vi_openapi import BASE, MOSCOW, quote_values
from app.infrastructure.database.product_identity import vi_order_pairs
from app.infrastructure.sources.vseinstrumenti.catalog_parser import (
    MEMBER,
    inspect_catalog,
    parse_catalog,
)
from app.infrastructure.sources.vseinstrumenti.openapi import OpenAPI

SOURCE = {
    "kind": "openapi",
    "adapter": "vi_openapi",
    "url": BASE,
    "config": {"region_id": MOSCOW, "quote_skus": ["15637706"]},
}


def test_order_pair_uses_current_source_labels_and_exact_key():
    old, api, other = uuid4(), uuid4(), uuid4()
    raw = [
        {"source_id": s, "source_item_key": key, "original_name": "Кран", "original_brand": "А"}
        for s in (old, api, other)
        for key in ("001", "002", "003", "004")
    ]
    incoming = [
        ((api, "002"), {"name": "Кран другой", "brand": "А"}, {}),
        ((old, "003"), {"name": "Кран", "brand": "А"}, {"missing_order_brand": True}),
        ((api, "004"), {"name": "Кран", "brand": "Б"}, {}),
        ((api, "1"), {"name": "Кран", "brand": "А"}, {}),
    ]
    assert vi_order_pairs(raw, incoming, None) == []
    assert vi_order_pairs(raw, incoming, (old, api)) == [((old, "001"), (api, "001"))]


XML = b"""<?xml version="1.0" encoding="UTF-8"?><!DOCTYPE yml_catalog SYSTEM "shops.dtd">
<yml_catalog date="2026-12-09 11:15:00"><shop>
<categories><category id="1">Tools</category><category id="2" parentId="1">Parts</category></categories>
<offers><offer id="111" available="true"><sku>15637706</sku><name>Widget VT.051.N.05</name><model>VT.051.N.05</model>
<vendor>Fixture</vendor><categoryId>2</categoryId><currencyId>RUR</currencyId><price>999</price></offer>
<offer id="222"><sku>0002</sku><name>Second</name><price>12</price></offer></offers></shop></yml_catalog>"""


def archive(xml=XML, member=MEMBER):
    buffer = io.BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as z:
        z.writestr(ZipInfo(member, (2026, 12, 9, 11, 15, 0)), xml, compress_type=ZIP_DEFLATED)
    return buffer.getvalue()


def quoted(price=850, stock=7):
    return {
        "sku": 15637706,
        "name": "Widget VT.051.N.05",
        "productCode": "VT.051.N.05",
        "brandName": "Fixture",
        "unit": "piece",
        "prices": {"price": price, "basePrice": 999},
        "stock": {"atWarehouse": stock},
        "breadcrumbs": ["Tools", "Parts"],
        "siteUrl": "https://www.vseinstrumenti.ru/test/",
        "deliveryDates": {"pickup": "2026-12-10"},
        "technicalSpecifications": [{"name": "Test", "value": "yes"}],
    }


def client(handler, secret=None):
    api = OpenAPI(
        SecretStr(uuid4().hex if secret is None else secret),
        2,
        lambda: httpx.MockTransport(handler),
    )
    api.throttle = lambda: None
    return api


def test_archive_and_products(tmp_path):
    secret = uuid4().hex
    calls = []

    def serve(r):
        assert (
            r.method == "GET" and r.url.host == "api.vseinstrumenti.ru" and r.url.scheme == "https"
        )
        assert r.headers["authorization"] == "Bearer " + secret
        assert "cookie" not in r.headers
        calls.append(r.url.path)
        if r.url.path.endswith("catalog"):
            assert not r.url.query
            return httpx.Response(200, content=archive())
        assert dict(r.url.params) == dict(
            search="15637706", regionId=MOSCOW, limit="40", offset="0", sort="asc", orderBy="price"
        )
        return httpx.Response(
            200, json={"regionId": MOSCOW, "products": [{"sku": "156377060"}, quoted()]}
        )

    api = client(serve, secret)
    path = tmp_path / "catalog.zip"
    file = api.download(SOURCE, path, None)
    assert file.filename == "catalog.xml.zip" and str(file.published_on) == "2026-12-09"
    parsed = parse_catalog(path, SOURCE, lambda *_: None)
    try:
        first, second = parsed.rows
        assert parsed.counts["product_rows"] == 2 and parsed.counts["priced_rows"] == 2
        assert first["source_key"] == "15637706" and first["values"]["model"] == "VT.051.N.05"
        assert first["values"]["listed_price"] == "999" and first["values"]["currency"] == "RUB"
        assert first["values"]["vat_mode"] == "unknown" and not first["values"].get("mpn")
        assert "products" not in first["raw"] and first["raw"]["price"] == "999"
        assert first["values"]["category_path"] == ["Tools", "Parts"]
        assert second["source_key"] == "0002" and second["values"]["listed_price"] == "12"
        assert not second["values"].get("available_quantity")
        assert list(parsed.rows) == [first, second]
    finally:
        parsed.rows.close()
    assert calls == ["/open-api/v1/catalog"]
    commercial = quote_values(api.quote(SOURCE, "15637706"), "15637706")
    assert commercial["retail_price"] == 999 and commercial["wholesale_price"] == 850
    assert commercial["available_quantity"] == 7
    assert calls == ["/open-api/v1/catalog", "/open-api/v1/products"]


@pytest.mark.parametrize(
    "body",
    [
        b"bad",
        archive()[:-20],
        archive(member="../new_msk.xml"),
        archive(XML.replace(b"shops.dtd", b"https://other.test/remote.dtd")),
        archive(XML.replace(b' SYSTEM "shops.dtd"', b' [<!ENTITY x "x">]')),
        archive(XML.replace(b"<sku>15637706", b"<sku>")),
        archive(b"<wrong/>"),
    ],
)
def test_reject_archive_before_green(tmp_path, body):
    path = tmp_path / "catalog.zip"
    api = client(lambda r: httpx.Response(200, content=body))
    with pytest.raises(SourceFormatError):
        api.download(SOURCE, path, None)
    assert not path.exists()


def test_version_hash_keeps_untyped_prices_and_preserves_explicit_tariffs():
    from app.domain.catalog import fingerprint
    from app.infrastructure.database.imports import commercial_hash, price_record

    plain = price_record(
        {"listed_price": "10", "price_flags": {"listed_price": "numeric"}}, "price_list"
    )
    assert plain["retail_price"] is None and plain["wholesale_price"] is None
    assert commercial_hash(plain) == fingerprint(
        {k: v for k, v in plain.items() if k not in {"retail_price", "wholesale_price"}}
    )
    explicit = price_record(
        {
            "listed_price": "10",
            "retail_price": "12",
            "wholesale_price": "8",
            "price_flags": {"listed_price": "numeric"},
        },
        "price_list",
    )
    assert (
        explicit["listed_price"] == 10
        and explicit["retail_price"] == 12
        and explicit["wholesale_price"] == 8
    )
    assert explicit["price_with_vat"] is None and explicit["price_without_vat"] is None
    assert commercial_hash(explicit) != commercial_hash(plain)


def test_source_limits_and_errors(tmp_path, caplog, monkeypatch):
    path = tmp_path / "catalog.zip"
    bad = client(lambda r: pytest.fail("Секрет не должен отправляться"), "")
    with pytest.raises(SourceAccessError, match="требуется"):
        bad.download(SOURCE, path, None)
    with pytest.raises(ValueError):
        bad.download({**SOURCE, "url": BASE + "@other.example"}, path, None)
    calls = []
    secret = uuid4().hex

    def denied(r):
        calls.append(r.url)
        return httpx.Response(
            500, json={"details": {"message": "invalid authorization token " + secret}}
        )

    with pytest.raises(SourceAccessError, match="авторизацию") as exc:
        client(denied, secret).download(SOURCE, path, None)
    assert len(calls) == 1 and secret not in str(exc.value) and secret not in caplog.text

    def redirect(r):
        calls.append(r.url)
        return httpx.Response(302, headers={"Location": "https://other.example/"})

    with pytest.raises(SourceAccessError, match="302"):
        client(redirect, secret).download(SOURCE, path, None)
    assert len(calls) == 2 and all(u.host == "api.vseinstrumenti.ru" for u in calls)
    waits = []
    monkeypatch.setattr("app.infrastructure.sources.vseinstrumenti.openapi.sleep", waits.append)
    responses = iter(
        [httpx.Response(429, headers={"Retry-After": "4"}), httpx.Response(200, content=archive())]
    )
    # Каталог возвращает срок повтора worker, не удерживая место в очереди.
    with pytest.raises(SourceAccessError) as limited:
        client(lambda r: next(responses)).download(SOURCE, path, None)
    assert limited.value.temporary and limited.value.retry_after == 4
    client(lambda r: next(responses)).download(SOURCE, path, None)
    assert not waits and str(inspect_catalog(path)) == "2026-12-09"
    with pytest.raises(SourceAccessError, match="304"):
        client(lambda r: httpx.Response(304)).download(SOURCE, path, None)
    previous = SourceDownload(BASE + "/v1/catalog", etag='"abc"')

    def conditional(r):
        assert r.headers["If-None-Match"] == '"abc"'
        return httpx.Response(304)

    assert client(conditional).download(SOURCE, path, previous).not_modified


def test_matching_region_sku_and_shape(tmp_path):
    for body, reason in [
        ({"regionId": str(uuid4()), "products": []}, "Регион"),
        ({"regionId": MOSCOW, "products": [{"sku": 156377060}]}, "точный SKU"),
        ({"regionId": MOSCOW, "products": {}}, "список"),
    ]:
        with pytest.raises(SourceFormatError, match=reason):
            client(lambda r, body=body: httpx.Response(200, json=body)).quote(SOURCE, "15637706")
    path = tmp_path / "catalog.zip"
    path.write_bytes(archive(XML.replace(b"<sku>0002", b"<sku>15637706")))
    parsed = parse_catalog(path, SOURCE, lambda *_: None)
    try:
        assert parsed.counts["repeat_rows"] == 1
        assert any(row.get("check_duplicate") for row in parsed.rows)
    finally:
        parsed.rows.close()


def test_sequential_products_share_tls_session_without_cookies():
    made = []

    def endpoint(request):
        assert request.url.host == "api.vseinstrumenti.ru" and "cookie" not in request.headers
        return httpx.Response(
            200,
            headers={"set-cookie": "sample=yes; Path=/"},
            json={"regionId": MOSCOW, "products": []},
        )

    def transport():
        made.append(True)
        return httpx.MockTransport(endpoint)

    api = client(endpoint)
    api.transport = transport
    for pos in (0, 40):
        api.search(dict(SOURCE, _vi_cycle="cycle"), "Parts", 40, pos)
    assert len(made) == 1
    api.search(dict(SOURCE, _vi_cycle="next"), "Parts", 40, 0)
    assert len(made) == 2
    api.close()
    api.search(SOURCE, "Parts", 40, 0)
    assert len(made) == 3


def test_pooled_connection_rejects_another_endpoint():
    from app.infrastructure.sources.http import PinnedTransport

    transport = PinnedTransport(single_host="example.org")
    with transport:
        for url in ("http://example.org/", "https://example.net/", "https://example.org:8443/"):
            with pytest.raises(SourceAccessError, match="хоста"):
                transport.handle_request(httpx.Request("GET", url))


def test_protocol_disconnect_uses_bounded_page_retry_and_fresh_connection():
    from app.infrastructure.database.vi_sync import retry_delay

    calls = []

    def endpoint(request):
        calls.append(int(request.url.params["offset"]))
        if len(calls) == 1:
            raise httpx.RemoteProtocolError("unexpected disconnect")
        return httpx.Response(200, json={"regionId": MOSCOW, "products": []})

    api = client(endpoint)
    src = dict(SOURCE, _vi_cycle="cycle")
    with pytest.raises(SourceAccessError, match="RemoteProtocolError") as error:
        api.search(src, "Parts", 40, 7760)
    assert api._catalog_client is None and calls == [7760]
    assert retry_delay(error.value, 0) == 5 and retry_delay(error.value, 5) is None
    assert api.search(src, "Parts", 40, 7760)["products"] == []
    assert calls == [7760, 7760]
    api.close()
