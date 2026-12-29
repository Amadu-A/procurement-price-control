# tests/test_ldrf_http.py
"""Контракт и отказы однократного экспорта ЛД без DNS и внешних соединений."""

import json
import logging
import os
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from hashlib import sha256
from secrets import token_urlsafe
from urllib.parse import urlsplit

import httpx
import pytest
from pydantic import SecretStr

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.domain.ldrf import URL
from app.infrastructure.sources import http, ldrf_http

PAYLOAD = b' {"products":[{"id":"1234"}]}\n'


class Pieces(httpx.SyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    def __iter__(self):
        yield from self.chunks


@pytest.fixture
def endpoint(monkeypatch, tmp_path):
    """Подменяем только DNS и сокетный транспорт, сохраняя проверку адреса и логический Host."""
    calls = []
    token = SecretStr(token_urlsafe())
    directory = tmp_path / "private"

    def resolve(host, port):
        assert host == httpx.URL(URL).host and port == 443
        return "192.0.2.1"

    def request(response, *, limit=ldrf_http.MAX_BYTES, credential=token):
        def send(transport, req):
            calls.append(req.method)
            assert calls == ["POST"]
            assert req.url.scheme == "https" and req.url.host == "192.0.2.1"
            assert req.url.raw_path == b"/api/v1/external/export/products"
            assert req.headers["Host"] == urlsplit(URL).hostname
            assert req.headers["Authorization"] == "ApiKey " + token.get_secret_value()
            assert req.headers["Accept"] == req.headers["Content-Type"] == "application/json"
            assert req.headers["Accept-Encoding"] == "identity"
            assert req.extensions["sni_hostname"] == httpx.URL(URL).host
            assert req.extensions["timeout"]["read"] == 330
            assert json.loads(req.read()) == {
                "SELECT": [
                    "id",
                    "productSku",
                    "name",
                    "price",
                    "prices",
                    "properties",
                    "warehouseStocks",
                ]
            }
            if isinstance(response, Exception):
                raise response
            return response

        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
        return ldrf_http.fetch(credential, directory, max_bytes=limit, read_timeout=330)

    monkeypatch.setattr(http, "public_ip", resolve)
    yield request, token.get_secret_value(), directory, calls
    assert not list(directory.glob("*.part"))


def test_stream_and_atomic_publication(endpoint):
    request, key, directory, calls = endpoint
    data = b'{"products":[{"id":"1234","name":"' + b"x" * 140000 + b'"}]}'

    def stream():
        yield data[:6]
        yield data[6:65536]
        [part] = directory.iterdir()
        assert part.suffix == ".part" and 0 < part.stat().st_size < len(data)
        if os.name == "posix":
            assert not part.stat().st_mode & 0o077
        yield data[65536:]

    result = request(
        httpx.Response(200, stream=Pieces(stream()), headers={"Content-Length": str(len(data))})
    )
    assert set(result) == {"sha256", "size", "http", "seconds", "end"}
    assert datetime.fromisoformat(result["end"]).tzinfo == UTC
    assert result["http"] == 200 and result["seconds"] >= 0
    assert calls == ["POST"] and key not in str(result)
    assert result["size"] == len(data) and result["sha256"] == sha256(data).hexdigest()
    [stored] = directory.iterdir()
    assert stored.name == result["sha256"] + ".json" and stored.read_bytes() == data


@pytest.mark.parametrize("credential", [None, SecretStr(""), SecretStr("\r\n")])
def test_missing_or_invalid_key_does_not_send(endpoint, credential):
    request, _, directory, calls = endpoint
    with pytest.raises(SourceAccessError, match="ЛД") as error:
        request(None, credential=credential)
    assert not error.value.temporary and not calls and not directory.exists()


@pytest.mark.parametrize("status", [301, 302, 307, 308, 401, 403, 429, 500, 503])
def test_no_redirect_retry_or_logging_reflection(endpoint, caplog, status):
    request, key, directory, calls = endpoint
    caplog.set_level(logging.DEBUG)
    response = httpx.Response(
        status,
        headers={"Location": "https://example.org/", "Retry-After": "123"},
        extensions={"reason_phrase": key.encode()},
        content=key.encode(),
    )
    with pytest.raises(SourceAccessError) as error:
        request(response)
    assert calls == ["POST"] and not list(directory.iterdir())
    assert error.value.http_status == status and error.value.retry_after == 123
    assert not error.value.temporary and not error.value.__context__
    assert key not in caplog.text + str(error.value)


def test_retry_after_date(endpoint):
    request, _, _, _ = endpoint
    after = format_datetime(datetime.now(UTC) + timedelta(seconds=180), usegmt=True)
    with pytest.raises(SourceAccessError) as error:
        request(httpx.Response(429, headers={"Retry-After": after}))
    assert 170 < error.value.retry_after <= 180 and not error.value.temporary


@pytest.mark.parametrize("escape", [False, True])
def test_no_secret_in_file_or_error_even_across_chunks(endpoint, escape):
    request, key, directory, _ = endpoint
    payload = "".join(f"\\u{ord(c):04x}" for c in key) if escape else key
    body = ('{"products":[{"name":"' + payload + '"}]}').encode()
    with pytest.raises(SourceFormatError) as error:
        request(httpx.Response(200, stream=Pieces(body[i : i + 1] for i in range(len(body)))))
    assert not list(directory.iterdir())
    assert not error.value.__context__ and key not in str(error.value)


@pytest.mark.parametrize(
    "headers,body,limit",
    [
        ({}, b"", 1024),
        ({}, b"<html>not json</html>", 1024),
        ({}, b'{"products":[{}]', 1024),
        ({}, b'{"error":"server"}', 1024),
        ({"Content-Length": str(len(PAYLOAD) + 1)}, PAYLOAD, 1024),
        ({"Content-Length": str(ldrf_http.MAX_BYTES + 1)}, PAYLOAD, 2 * ldrf_http.MAX_BYTES),
        ({"Content-Range": "bytes 0-19/500"}, PAYLOAD, 1024),
        ({"Content-Encoding": "gzip"}, PAYLOAD, 1024),
        ({}, PAYLOAD, len(PAYLOAD) - 1),
    ],
)
def test_incomplete_or_excessive_response(endpoint, headers, body, limit):
    request, _, directory, _ = endpoint
    with pytest.raises(SourceFormatError) as error:
        request(httpx.Response(200, stream=Pieces([body]), headers=headers), limit=limit)
    assert error.value.http_status == 200 and not list(directory.iterdir())


@pytest.mark.parametrize(
    "error", [httpx.ReadTimeout, httpx.ConnectError, httpx.RemoteProtocolError]
)
def test_network_failure_drops_request_context(endpoint, error):
    request, key, directory, calls = endpoint
    with pytest.raises((SourceAccessError, SourceFormatError)) as caught:
        request(error(key))
    assert calls == ["POST"] and not list(directory.iterdir())
    assert key not in str(caught.value) and not caught.value.__context__
    assert not getattr(caught.value, "temporary", False)


def test_slow_stream_has_total_deadline(monkeypatch, endpoint):
    request, _, directory, calls = endpoint
    clock = [0]
    monkeypatch.setattr(ldrf_http, "monotonic", lambda: clock[0])

    def stream():
        yield PAYLOAD[:-2]
        clock[0] += 2701
        yield PAYLOAD[-2:]

    with pytest.raises(SourceAccessError, match="время") as error:
        request(httpx.Response(200, stream=Pieces(stream())))
    assert calls == ["POST"] and not error.value.temporary and not list(directory.iterdir())
