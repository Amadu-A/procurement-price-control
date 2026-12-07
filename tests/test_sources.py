# tests/test_sources.py
"""Проверки форматов, полноты и ограничений интернет-источника."""

from datetime import date
from urllib.parse import parse_qs
from zipfile import ZipFile

import httpx
import pytest

from app.application.source_ports import (
    SourceAccessError,
    SourceCredentials,
    SourceDownload,
    SourceFormatError,
)
from app.domain.catalog import identity_key
from app.domain.completeness import issues
from app.infrastructure.sources import http
from app.infrastructure.sources.generic import GenericParser
from app.infrastructure.sources.santech.parser import SantechParser


def write_book(tmp_path, build, rows):
    path = tmp_path / "catalog.xlsx"
    path.write_bytes(build(rows))
    return path


def test_santech_preserves_groups_repeats_and_unknowns(tmp_path, xlsx, settings):
    path = write_book(
        tmp_path,
        xlsx,
        [
            ["Прайс на 04.12.2026"],
            [
                "Номер ЕНС",
                "Номер JDE",
                "Артикул",
                "Наименование",
                "Цена с НДС",
                "Цена без НДС",
                "info",
            ],
            ["Товарное направление: Арматура"],
            ["Товарная категория: Краны"],
            ["Шаровые"],
            [
                "001",
                "007",
                "0001",
                "Кран X",
                "120,10",
                "100,08",
                '=HYPERLINK("https://catalog.example/item","X")',
            ],
            ["Товарная категория: Регуляторы"],
            [
                "001",
                "007",
                "0001",
                "Кран X",
                "120,10",
                "100,08",
                '=HYPERLINK("https://catalog.example/item","X")',
            ],
            ["002", None, None, "Кран Y", "По запросу", None],
        ],
    )
    result = SantechParser(settings).parse(path, lambda *_: None)
    first, repeat, last = result.rows
    assert result.price_date == date(2026, 12, 4)
    assert result.counts["unique_ens"] == 2
    assert result.counts["repeat_rows"] == 1
    assert [row["primary"] for row in result.rows] == [True, False, True]
    assert first["values"]["category_path"] == ["Арматура", "Краны", "Шаровые"]
    assert repeat["values"]["category_path"] == ["Арматура", "Регуляторы"]
    assert first["values"]["info_url"] == "https://catalog.example/item"
    assert first["values"]["ens_number"] == "001"
    assert first["values"]["article"] == "0001"
    assert first["values"]["price_without_vat"] == "100.08"
    assert first["values"]["price_with_vat"] == "120.10"
    assert last["values"]["price_flags"]["price_with_vat"] == "on_request"
    assert last["values"]["price_with_vat"] is None
    assert last["values"]["unit"] is None


def test_santech_reports_conflicting_repeated_ens(tmp_path, xlsx, settings):
    path = write_book(
        tmp_path,
        xlsx,
        [
            ["Прайс 04.12.2026"],
            ["ЕНС", "Наименование", "Цена с НДС"],
            ["212", "Товар", 100],
            ["212", "Товар", 101],
        ],
    )
    result = SantechParser(settings).parse(path, lambda *_: None)
    assert result.counts["errors"] == 1
    assert result.issues == [
        {"row": 4, "ens": "212", "previous_row": 3, "reason": "Противоречащий ЕНС"}
    ]


def test_generic_configured_headers_and_fingerprints(tmp_path, xlsx, settings):
    path = write_book(
        tmp_path,
        xlsx,
        [
            ["Товар", "Стоимость", "Изготовитель"],
            ["Насос", "По запросу", None],
            ["Фильтр", 35, "Производитель"],
        ],
    )
    config = {"columns": {"name": "Товар", "listed_price": "Стоимость"}}
    rows = GenericParser(settings).parse_configured(path, config, lambda *_: None).rows
    assert rows[0]["source_key"] != rows[1]["source_key"]
    assert rows[0]["values"]["manufacturer"] is None
    assert rows[1]["values"]["listed_price"] == "35"


@pytest.mark.parametrize("policy", ["broken", "encrypted_or_macro", "formula", "unknown_headers"])
def test_rejects_malformed_and_unsafe_files(tmp_path, xlsx, settings, policy):
    path = tmp_path / "bad.xlsx"
    match policy:
        case "broken":
            path.write_bytes(b"not a spreadsheet")
        case "encrypted_or_macro":
            with ZipFile(path, "w") as archive:
                archive.writestr("[Content_Types].xml", "")
                archive.writestr("xl/workbook.xml", "")
                archive.writestr("xl/vbaProject.bin", "none")
        case "formula":
            path.write_bytes(xlsx([["Наименование", "Цена"], ["Товар", "=1+1"]]))
        case "unknown_headers":
            path.write_bytes(xlsx([["N", "X"], ["Товар", 10]]))
    with pytest.raises(SourceFormatError):
        GenericParser(settings).parse_configured(path, {}, lambda *_: None)


def test_maker_and_variation_are_part_of_identity():
    fields = {"manufacturer": "Завод", "mpn": "010-02", "unit": "шт.", "model": "версия 1"}
    identity = identity_key("supplier-a", "123", fields)
    assert identity == identity_key("supplier-b", "xyz", {**fields, "manufacturer": "ЗАВОД"})
    assert identity != identity_key("supplier-b", "xyz", {**fields, "manufacturer": "другой"})
    assert identity != identity_key("supplier-b", "xyz", {**fields, "model": "версия 2"})
    assert identity_key("supplier-a", "xyz", {}) != identity_key("supplier-b", "xyz", {})


def test_completeness_rejects_large_changes_and_coverage_loss():
    baseline = {"product_rows": 100, "unique_ens": 100, "priced_rows": 95, "categories": 8}
    incoming = {"product_rows": 96, "unique_ens": 96, "priced_rows": 70, "categories": 5}
    report = issues(incoming, baseline, {}, {"unique_ens": 60})
    assert len(report) == 3
    assert issues(baseline, baseline, {}, {"unique_ens": 80}) == []


def test_price_link_must_be_unambiguous():
    html = b"<a href='/price.xlsx'>File</a><a href='/price.xlsx'>file</a>"
    assert (
        http.find_link(html, "https://catalog.example/publication", "file")
        == "https://catalog.example/price.xlsx"
    )
    with pytest.raises(SourceFormatError, match="разные"):
        http.find_link(html + b"<a href='/other.xlsx'>file</a>", "https://catalog.example", "file")


def test_santech_keeps_its_publication_rule(tmp_path, supply_session, xlsx):
    label = "Прайс лист Сантехкомплект"
    page = (
        "<meta charset='utf-8'>"
        f"<a href='/conditions.pdf'>{label}</a><a href='/price.xlsx'>{label}</a>"
        "<a href='/other.xlsx'>Другой прайс</a>"
    ).encode()
    content = xlsx([["ЕНС", "Наименование", "Цена с НДС"], ["001", "Кран", 100]])

    def respond(request):
        match request.url.path:
            case "/robots.txt":
                return httpx.Response(404)
            case "/publication":
                return httpx.Response(200, content=page, headers={"Content-Type": "text/html"})
            case "/price.xlsx":
                return httpx.Response(200, content=content)
            case _:
                pytest.fail(f"Неожиданный путь {request.url.path}")

    supply_session(respond)
    source = {**config(), "url": "https://supplier.example/publication", "adapter": "santech"}
    result = http.SupplierHTTP(5, 100_000).download(source, tmp_path / "santech.xlsx", None)
    assert result.url.endswith("/price.xlsx")


def test_http_200_with_spoofed_xlsx_metadata_is_rejected(tmp_path, supply_session):
    bad = tmp_path / "spoofed.zip"
    with ZipFile(bad, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("xl/workbook.xml", "<html>Access denied</html>")
    supply_session(
        lambda request: (
            httpx.Response(404)
            if request.url.path == "/robots.txt"
            else httpx.Response(200, content=bad.read_bytes())
        )
    )
    output = tmp_path / "file.xlsx"
    with pytest.raises(SourceFormatError, match="XLSX") as error:
        http.SupplierHTTP(5, 100_000).download(config(), output, None)
    assert error.value.http_status == 200 and not output.exists()


def test_public_ip_rejects_a_mixed_dns_answer(monkeypatch):
    monkeypatch.setattr(
        http.socket,
        "getaddrinfo",
        lambda *_a, **_k: [
            (2, 1, 0, "", ("93.184.216.34", 443)),
            (2, 1, 0, "", ("127.0.0.1", 443)),
        ],
    )
    with pytest.raises(SourceAccessError, match="публичным"):
        http.public_ip("supplier.example", 443)


@pytest.fixture
def supply_session(monkeypatch):
    monkeypatch.setattr(http, "public_ip", lambda _host, _port: "93.184.216.34")

    def attach(handler):
        monkeypatch.setattr(
            http.httpx, "HTTPTransport", lambda **_kwargs: httpx.MockTransport(handler)
        )

    return attach


def config():
    return {
        "url": "https://supplier.example/price.xlsx",
        "kind": "xlsx",
        "adapter": "generic",
        "config": {"allowed_hosts": ["supplier.example"]},
    }


def test_etag_and_dns_pin_are_sent_on_exact_url(tmp_path, supply_session):
    def response(request):
        assert request.url.host == "93.184.216.34"
        assert request.headers["Host"] == "supplier.example"
        assert request.extensions["sni_hostname"] == "supplier.example"
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        assert request.headers["If-None-Match"] == '"prior"'
        return httpx.Response(304)

    supply_session(response)
    path = tmp_path / "data.xlsx"
    result = http.SupplierHTTP(10, 500).download(
        config(),
        path,
        SourceDownload(config()["url"], '"prior"'),
    )
    assert result.not_modified
    assert not path.exists()


@pytest.mark.parametrize(
    ("case", "exception", "detail"),
    [
        ("robots", SourceAccessError, "robots.txt"),
        ("redirect", SourceAccessError, "не разрешён"),
        ("403", SourceAccessError, "403"),
        ("429", SourceAccessError, "429"),
        ("timeout", SourceAccessError, "время"),
        ("type", SourceFormatError, "Content-Type"),
        ("large", SourceAccessError, "размер"),
    ],
)
def test_downloads_fail_with_real_reason(tmp_path, supply_session, case, exception, detail):
    def response(request):
        if request.url.path == "/robots.txt":
            if case == "robots":
                return httpx.Response(200, content=b"User-agent: *\nDisallow: /price.xlsx")
            return httpx.Response(404)
        match case:
            case "redirect":
                return httpx.Response(302, headers={"location": "https://other.example/price.xlsx"})
            case "timeout":
                raise httpx.ReadTimeout("timeout")
            case "type":
                return httpx.Response(200, headers={"Content-Type": "text/plain"})
            case "large":
                return httpx.Response(
                    200, headers={"Content-Type": "application/zip"}, content=b"0" * 501
                )
            case _:
                return httpx.Response(int(case))

    supply_session(response)
    with pytest.raises(exception, match=detail):
        http.SupplierHTTP(10, 500).download(config(), tmp_path / "price.xlsx", None)


def test_downloads_real_xlsx_without_extension_or_mime(tmp_path, supply_session, xlsx):
    content = xlsx([["Наименование", "Цена"], ["Товар", 100]])

    def respond(request):
        match request.url.path:
            case "/robots.txt":
                return httpx.Response(404)
            case "/publication":
                return httpx.Response(
                    200, text="<a href='/download' download='price.xlsx'>Прайс</a>"
                )
            case "/download":
                return httpx.Response(200, content=content)
            case _:
                pytest.fail(f"Неожиданный путь {request.url.path}")

    supply_session(respond)
    path = tmp_path / "received.xlsx"
    source = {**config(), "url": "https://supplier.example/download"}
    assert http.SupplierHTTP(5, 100_000).download(source, path, None).url == source["url"]
    assert path.read_bytes() == content
    source["url"] = "https://supplier.example/publication"
    assert http.SupplierHTTP(5, 100_000).download(source, path, None).url.endswith("/download")
    assert path.read_bytes() == content


def test_basic_challenge_and_redirect_never_send_credentials_to_another_origin(
    tmp_path, supply_session, xlsx
):
    content = xlsx([["Товар", "Цена"], ["Кран", 14]])
    password = "supplier-test-pass"

    def respond(request):
        host = request.headers["host"]
        if host != "supplier.example":
            assert "Authorization" not in request.headers and "Cookie" not in request.headers
            return (
                httpx.Response(404)
                if request.url.path == "/robots.txt"
                else httpx.Response(200, content=content)
            )
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if "Authorization" not in request.headers:
            return httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="supplier"'})
        raw = request.headers["Authorization"]
        assert raw == "Basic dGVzdC1vcGVyYXRvcjpzdXBwbGllci10ZXN0LXBhc3M="
        return httpx.Response(
            302,
            headers={
                "Location": "https://files.supplier.example/download",
                "Set-Cookie": "vendor_session=private; Domain=supplier.example; Secure; Path=/",
            },
        )

    supply_session(respond)
    source = {
        **config(),
        "auth_required": True,
        "auth_credentials_encrypted": "ciphertext",
        "config": {"allowed_hosts": ["supplier.example", "files.supplier.example"]},
    }
    client = http.SupplierHTTP(5, 100_000, lambda *_: SourceCredentials("test-operator", password))
    assert (
        client.download(source, tmp_path / "basic.xlsx", None).url
        == "https://files.supplier.example/download"
    )


_LOGIN_PAGE = """
<html><form action="/session" method="POST">
  <input type="hidden" name="csrf_token" value="private-csrf">
  <input autocomplete="username" name="email" type="email">
  <input type="password" name="secret">
  <button type="submit">Вход</button>
</form></html>
"""


@pytest.mark.parametrize("mode", ["success", "wrong", "missing", "captcha", "external_action"])
def test_html_form_login_keeps_csrf_and_session(tmp_path, supply_session, xlsx, mode):
    content = xlsx([["Наименование", "Цена"], ["Кран", 100]])
    login = "mail@supplier.example"
    password = " secret+password "
    posted = []

    def respond(request):
        assert request.headers["Host"] == "supplier.example"
        assert "Authorization" not in request.headers
        cookies = request.headers.get("cookie", "")
        match request.url.path:
            case "/robots.txt":
                return httpx.Response(404)
            case "/price.xlsx":
                if "supplier_session=authorized" in cookies:
                    return httpx.Response(200, content=content)
                return httpx.Response(302, headers={"Location": "/sign-in"})
            case "/sign-in":
                page = _LOGIN_PAGE
                if mode == "captcha":
                    page += "<div data-sitekey='site'></div>"
                if mode == "external_action":
                    page = page.replace(
                        'action="/session"', 'action="https://other.example/session"'
                    )
                return httpx.Response(
                    200,
                    text=page,
                    headers={
                        "Set-Cookie": "prelogin=stage; Secure; Path=/",
                    },
                )
            case "/session":
                posted.append(True)
                assert request.method == "POST" and "prelogin=stage" in cookies
                assert request.headers["Origin"] == "https://supplier.example"
                assert request.headers["Referer"] == "https://supplier.example/sign-in"
                assert parse_qs(request.content.decode()) == {
                    "csrf_token": ["private-csrf"],
                    "email": [login],
                    "secret": [password],
                }
                if mode == "wrong":
                    return httpx.Response(200, text=_LOGIN_PAGE)
                return httpx.Response(
                    302,
                    headers={
                        "Location": "/price.xlsx",
                        "Set-Cookie": "supplier_session=authorized; Secure; Path=/",
                    },
                )
            case _:
                pytest.fail(f"Неожиданный путь {request.url.path}")

    supply_session(respond)
    source = {
        **config(),
        "auth_required": mode != "missing",
        "auth_credentials_encrypted": "ciphertext",
    }
    client = http.SupplierHTTP(5, 100_000, lambda *_: SourceCredentials(login, password))
    file = tmp_path / "form.xlsx"
    if mode == "success":
        assert client.download(source, file, None).url == source["url"]
        assert posted == [True] and file.read_bytes() == content
    else:
        message = {
            "wrong": "Ошибка авторизации",
            "missing": "Требуется авторизация",
            "captcha": "не поддерживается",
            "external_action": "не поддерживается",
        }[mode]
        with pytest.raises(SourceAccessError, match=message) as error:
            client.download(source, file, None)
        assert error.value.http_status == 200
        assert (
            login not in str(error.value)
            and password not in str(error.value)
            and "private-csrf" not in str(error.value)
        )
        assert not file.exists()
        assert posted == ([True] if mode == "wrong" else [])


@pytest.mark.parametrize(
    ("status", "message"),
    [(401, "Ошибка авторизации"), (403, "Доступ запрещён"), (404, "Прайс не найден")],
)
def test_access_error_has_final_status(tmp_path, supply_session, status, message):
    supply_session(
        lambda request: httpx.Response(404 if request.url.path == "/robots.txt" else status)
    )
    with pytest.raises(SourceAccessError, match=message) as error:
        http.SupplierHTTP(5, 100_000).download(config(), tmp_path / "unused.xlsx", None)
    assert error.value.http_status == status
