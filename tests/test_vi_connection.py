# tests/test_vi_connection.py
"""Проверки кабинета на управляемом сайте, изоляции сессии и отказов по этапам."""

import asyncio
import logging
import os
from contextlib import contextmanager

import httpx
import pytest

from app.application.source_ports import (
    BrowserUnavailable,
    SourceAccessError,
    SourceConnectionResult,
    SourceCredentials,
    SourceFormatError,
)
from app.application.supplier_connections import SupplierConnections
from app.application.supplier_profiles import VI_EXPORT, VI_HOST, VI_PATH
from app.infrastructure.source_credentials import CredentialsCipher
from app.infrastructure.sources import http
from app.infrastructure.sources.auth.gate import LoginGate
from app.infrastructure.sources.auth.registry import adapter_for
from app.infrastructure.sources.browser import BrowserPublication

URL = "https://" + VI_HOST + VI_PATH
SOURCE = {
    "id": "test-source",
    "url": URL,
    "kind": "xlsx",
    "adapter": "generic",
    "auth_required": True,
    "auth_credentials_encrypted": "local-test",
    "config": {"allowed_hosts": [VI_HOST, VI_EXPORT]},
}
CREDS = SourceCredentials("user@example.test", "qa-only-password")
GRID = os.getenv("PPC_TEST_GRID_URL")

HTML = """<html><meta charset="utf-8"><main><button id="open">Вход или регистрация</button></main>
<script>
const main=document.querySelector('main');
document.querySelector('#open').onclick=()=>{
main.innerHTML='<input name="login"><button id="next">Продолжить</button>';
document.querySelector('#next').onclick=async()=>{
const reply=await fetch('/auth/login',{method:'POST',body:main.querySelector('input').value});
if (!reply.ok)return;
main.innerHTML=await reply.text();
const method=document.querySelector('#method');
if(method) method.onclick=()=>{
main.innerHTML='<input type="password"><button id="enter">Войти</button>';
document.querySelector('#enter').onclick=async()=>{
const res=await fetch('/auth/password',{method:'POST',body:main.querySelector('input').value});
if(res.ok)main.innerHTML=await res.text();
};};};};
</script></html>"""
LINK = '<a data-qa="download-file" href="https://export.vseinstrumenti.ru/b2b_export/price/">Скачать прайс-лист</a><button>Добавить в заказ</button>'


def test_cabinet_registry_and_single_login_gate(tmp_path):
    assert adapter_for(URL) and adapter_for("https://" + VI_HOST + "/") is None
    assert adapter_for(URL.replace(VI_HOST, "evil." + VI_HOST)) is None
    assert adapter_for(URL.replace("https:", "http:")) is None
    gate = LoginGate(tmp_path)
    with pytest.raises(ValueError, match="Отказ"):
        with gate.session(URL) as send:
            send()
            with pytest.raises(SourceAccessError, match="Уже"):
                with LoginGate(tmp_path).session(URL):
                    pass
            raise ValueError("Отказ")
    with pytest.raises(SourceAccessError, match="Недавно"):
        with gate.session(URL) as send:
            send()


def test_cabinet_http_refusal_sanitizes_resource():
    adapter = adapter_for(URL)
    assert adapter is not None
    sensitive = "/auth/login/private-session?ticket=private-ticket#private-fragment"
    error = adapter.http_failure(403, "POST", "https://" + VI_HOST + sensitive, "fetch")
    assert error.http_status == 403
    assert str(error) == (
        f"Поставщик вернул HTTP 403 · POST https://{VI_HOST}/auth/login/… · тип ресурса fetch"
    )
    for authority in ["foreign.example", VI_HOST + ":8443", "operator:password@" + VI_HOST]:
        error = adapter.http_failure(401, "GET", "https://" + authority + sensitive, "document")
        assert str(error) == "Поставщик вернул HTTP 401 · GET адрес скрыт · тип ресурса document"


def test_prelogin_denial_does_not_start_browser(monkeypatch, tmp_path):
    calls = []

    def upstream(req):
        calls.append(req.url.path)
        return httpx.Response(403)

    monkeypatch.setattr(http, "PinnedTransport", lambda: httpx.MockTransport(upstream))
    downloader = http.SupplierHTTP(
        5, 50000, lambda *_: CREDS, renderer=object(), login_gate=LoginGate(tmp_path)
    )
    with pytest.raises(SourceAccessError, match="robots.txt.*403"):
        downloader.download(SOURCE, tmp_path / "book", None)
    assert calls == ["/robots.txt"]


def test_unavailable_browser_is_reported(monkeypatch, tmp_path):
    monkeypatch.setattr(
        http, "PinnedTransport", lambda: httpx.MockTransport(lambda req: httpx.Response(404))
    )

    @contextmanager
    def offline(self, timeout):
        raise httpx.ConnectError("offline")
        yield

    monkeypatch.setattr(BrowserPublication, "browser", offline)
    downloader = http.SupplierHTTP(
        5,
        50000,
        lambda *_: CREDS,
        renderer=BrowserPublication("http://testgrid"),
        login_gate=LoginGate(tmp_path),
    )
    with pytest.raises(BrowserUnavailable, match="Chromium"):
        downloader.download(SOURCE, tmp_path / "book", None)


@pytest.mark.asyncio
async def test_parallel_checks_and_save_reuse_result(tmp_path, settings, monkeypatch):
    from time import sleep

    cipher = CredentialsCipher(settings.supplier_credentials_key.get_secret_value())
    src = {**SOURCE, "auth_credentials_encrypted": cipher.encrypt(URL, CREDS)}
    checks = SupplierConnections(None, None, cipher, tmp_path)
    calls = []

    def checked(_):
        calls.append(1)
        sleep(0.05)
        return SourceConnectionResult(True, 200)

    monkeypatch.setattr(checks, "fetch_for_check", checked)
    a, b = await asyncio.gather(checks.probe(src), checks.probe(src))
    c = await checks.probe(
        {**src, "auth_credentials_encrypted": cipher.encrypt(URL, CREDS)}, reuse=True
    )
    assert a == b == c and calls == [1]


@pytest.mark.skipif(not GRID, reason="Нужен Selenium Chromium")
@pytest.mark.parametrize(
    "scenario",
    [
        "ok",
        "already",
        "exempt",
        "cabinet_denied",
        "password",
        "factor",
        "captcha",
        "page403",
        "form403",
        "asset403",
        "export403",
        "export_redirect403",
        "html",
        "other_host",
        "secret_url",
    ],
)
def test_cabinet_in_chromium(scenario, tmp_path, monkeypatch, xlsx, caplog):
    caplog.set_level(logging.INFO, logger="httpx")
    scoped = scenario in {"exempt", "cabinet_denied"}
    source = SOURCE
    if scoped:
        settings_service = SupplierConnections(None, None, None, tmp_path)
        source = {**SOURCE, **settings_service.settings(SOURCE, {})}
        assert set(source["config"]["robots_exempt_hosts"]) == {VI_HOST, VI_EXPORT}
    original = xlsx([["Код", "Товар", "Цена"], ["001", "Насос", 100]])
    posts = []
    seen = []

    def upstream(req):
        assert req.url.host in {VI_HOST, VI_EXPORT}
        seen.append((req.url.host, req.url.path))
        if req.url.path == "/robots.txt":
            assert not scoped, (
                "Оба явно согласованных хоста должны пропускать только чтение robots.txt"
            )
            return httpx.Response(404)
        if req.url.host == VI_EXPORT:
            assert "authorization" not in req.headers
            assert CREDS.password not in str(req.url) and CREDS.username not in str(req.url)
            assert b"qa-only" not in req.content
            assert "host-only" not in req.headers.get("cookie", "")
            assert CREDS.password not in req.headers.get("cookie", "")
            if scenario not in {"already", "exempt"}:
                assert "price-session=authorized" in req.headers.get("cookie", "")
            if scenario == "export_redirect403" and req.url.path == "/b2b_export/price/":
                return httpx.Response(
                    302, headers={"Location": "/b2b_export/price/download?ticket=private-qa-ticket"}
                )
            if scenario in {"export403", "export_redirect403"}:
                return httpx.Response(403)
            if scenario == "html":
                return httpx.Response(
                    200, text="<html>Вход</html>", headers={"Content-Type": "text/html"}
                )
            return httpx.Response(200, content=original)
        if scenario == "asset403" and req.url.path == "/assets/login.js":
            return httpx.Response(403)
        if req.url.path == VI_PATH:
            if scenario in {"page403", "cabinet_denied"}:
                return httpx.Response(403)
            body = (
                LINK
                if scenario in {"already", "exempt"}
                else '<p data-sitekey="qa">CAPTCHA</p>'
                if scenario == "captcha"
                else HTML
            )
            if scenario == "asset403":
                body = body.replace(
                    "<script>",
                    '<script src="/assets/login.js?ticket=private-qa-ticket"></script><script>',
                )
            elif scenario == "form403":
                body = body.replace("'/auth/login'", "'/auth/login?ticket=private-qa-ticket'")
            return httpx.Response(
                200,
                text=body,
                headers={
                    "Content-Type": "text/html; charset=utf-8",
                    "Set-Cookie": "host-only=sample; Secure; Path=/",
                },
            )
        assert req.method == "POST" and req.url.path in {"/auth/login", "/auth/password"}
        posts.append(req.url.path)
        if req.url.path == "/auth/login":
            assert req.content.decode() == CREDS.username
            if scenario == "form403":
                return httpx.Response(403)
            body = (
                '<input autocomplete="one-time-code">'
                if scenario == "factor"
                else '<button id="method">Войти по паролю</button>'
            )
            return httpx.Response(200, text=body)
        assert req.content.decode() == CREDS.password
        if scenario == "password":
            return httpx.Response(200, text="<p>Неверный пароль</p>")
        if scenario == "other_host":
            return httpx.Response(200, text=LINK.replace(VI_EXPORT, "foreign.example"))
        href = LINK.replace('price/"', 'price/?ticket=private-qa-ticket"')
        if scenario == "secret_url":
            href = LINK.replace('price/"', "price/?ticket=" + CREDS.password + '"')
        return httpx.Response(
            200,
            text=href,
            headers=[
                (
                    "Set-Cookie",
                    "price-session=authorized; Domain=.vseinstrumenti.ru; Path=/; Secure; HttpOnly",
                ),
                (
                    "Set-Cookie",
                    "legacy=" + CREDS.password + "; Domain=.vseinstrumenti.ru; Path=/; Secure",
                ),
            ],
        )

    monkeypatch.setattr(http, "PinnedTransport", lambda: httpx.MockTransport(upstream))
    client = http.SupplierHTTP(
        18,
        100000,
        lambda *_: CREDS,
        renderer=BrowserPublication(GRID),
        login_gate=LoginGate(tmp_path / "lock"),
    )
    dst = tmp_path / "book.xlsx"
    if scenario in {"ok", "already", "exempt"}:
        downloaded = client.download(source, dst, None)
        assert downloaded.filename.endswith(".xlsx") and dst.read_bytes() == original
        assert "ticket" not in downloaded.url
        assert len(posts) == (2 if scenario == "ok" else 0)
    else:
        message = {
            "password": "отклонил пароль",
            "factor": "второй фактор",
            "captcha": "CAPTCHA",
            "page403": "Открытие страницы кабинета.*403",
            "cabinet_denied": "Открытие страницы кабинета.*403",
            "form403": "403",
            "asset403": "Открытие страницы кабинета.*403",
            "export403": "Скачивание прайса.*403",
            "export_redirect403": "Скачивание прайса.*403",
            "html": "XLSX",
            "other_host": "Ссылка кабинета",
            "secret_url": "Адрес выгрузки содержит учётные данные",
        }[scenario]
        with pytest.raises((SourceAccessError, SourceFormatError), match=message) as failure:
            client.download(source, dst, None)
        assert not dst.exists()
        expected_request = {
            "page403": ("GET", URL, "document"),
            "cabinet_denied": ("GET", URL, "document"),
            "asset403": ("GET", f"https://{VI_HOST}/assets/login.js", "script"),
            "form403": ("POST", f"https://{VI_HOST}/auth/login", "fetch"),
            "export403": ("GET", f"https://{VI_EXPORT}/b2b_export/price/", "download"),
            "export_redirect403": (
                "GET",
                f"https://{VI_EXPORT}/b2b_export/price/download",
                "download",
            ),
        }.get(scenario)
        if expected_request:
            method, address, resource = expected_request
            assert failure.value.http_status == 403
            assert str(failure.value).endswith(
                f"HTTP 403 · {method} {address} · тип ресурса {resource}"
            )
            assert not any(
                s in str(failure.value)
                for s in (CREDS.username, CREDS.password, "private-qa-ticket")
            )
        if scenario in {"page403", "cabinet_denied", "asset403"}:
            assert not posts and all(host != VI_EXPORT for host, _ in seen)
    assert all(posts.count(p) == 1 for p in posts)
    assert CREDS.password not in caplog.text and CREDS.username not in caplog.text
    assert "private-qa-ticket" not in caplog.text


def test_general_supplier_policy_is_scoped_and_overridable(tmp_path):
    checks = SupplierConnections(None, None, None, tmp_path)
    cfg = checks.settings(
        None,
        {
            "url": "https://shop.example/price",
            "enabled": True,
            "config": {"allowed_hosts": ["cdn.example"]},
        },
    )
    assert cfg["config"]["robots_exempt_hosts"] == ["cdn.example", "shop.example"]
    narrowed = checks.settings(
        cfg, {"config": {**cfg["config"], "robots_exempt_hosts": ["shop.example"]}}
    )
    assert narrowed["config"]["robots_exempt_hosts"] == ["shop.example"]
    assert cfg["config"]["respect_robots_txt"] is False
    strict = checks.settings(cfg, {"respect_robots_txt": True})
    assert "robots_exempt_hosts" not in strict["config"]
    assert (
        checks.settings(strict, {"config": {"link_text": "Скачать"}})["config"][
            "respect_robots_txt"
        ]
        is True
    )
    changed = checks.settings(cfg, {"url": "https://second.example/latest"})
    assert (
        changed["config"]["respect_robots_txt"] is True
        and "robots_exempt_hosts" not in changed["config"]
    )
