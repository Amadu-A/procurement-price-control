# tests/test_petrovich_egress.py
"""DNS, CONNECT, передача TLS и закрытие сессий без реальных сокетов."""

import asyncio
import socket
from unittest.mock import AsyncMock, Mock

import pytest

from app.infrastructure.sources import petrovich_egress as gateway

HOST = "moscow.petrovich.ru"
REQUEST = (
    f"CONNECT {HOST}:443 HTTP/1.1\r\nHost: {HOST}:443\r\nProxy-Connection: keep-alive\r\n\r\n"
).encode()


def record(ip, scope=0):
    v6 = ":" in ip
    return (
        socket.AF_INET6 if v6 else socket.AF_INET,
        socket.SOCK_STREAM,
        socket.IPPROTO_TCP,
        "",
        (ip, 443, 0, scope) if v6 else (ip, 443),
    )


@pytest.fixture
async def network(monkeypatch):
    dns = AsyncMock(return_value=[record("93.184.216.34")])
    dial = AsyncMock()
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
    monkeypatch.setattr(asyncio, "open_connection", dial)
    return dns, dial


class Writer:
    def __init__(self):
        self.data = bytearray()
        self.written = asyncio.Event()
        self.closed = False
        self.transport = Mock()

    def write(self, data):
        self.data.extend(data)
        self.written.set()

    async def drain(self):
        pass

    def close(self):
        self.closed = True

    async def wait_closed(self):
        assert self.closed


def test_domains_and_connect_only():
    for host in ["PETROVICH.ru", HOST, "p-static.ru", "static-1.a.p-static.ru"]:
        expected = host.lower()
        assert gateway.allowed_host(host)
        assert gateway._destination(REQUEST.replace(HOST.encode(), host.encode())) == expected
    for forbidden in (
        "",
        "petrovich.ru.",
        "127.0.0.1",
        "evilpetrovich.ru",
        "p-static.ru.example",
        "a..petrovich.ru",
        "-cdn.p-static.ru",
        "а.petrovich.ru",
        "a" * 64 + ".petrovich.ru",
        "petrovich.ru:443",
        "127.0.0.1@petrovich.ru",
        "petrovich.ru/path",
    ):
        assert not gateway.allowed_host(forbidden)
        with pytest.raises(ValueError):
            gateway._destination(REQUEST.replace(HOST.encode(), forbidden.encode()))


@pytest.mark.parametrize(
    "request_bytes",
    [
        REQUEST.replace(b"CONNECT", b"GET"),
        REQUEST.replace(b":443", b":80"),
        REQUEST.replace(b"Host: moscow", b"Host: static"),
        REQUEST.replace(b"Proxy-Connection: keep-alive", b"Host: moscow.petrovich.ru:443"),
        REQUEST.replace(b"Proxy-Connection", b"Transfer-Encoding"),
        REQUEST.replace(b"Proxy-Connection", b"Proxy-Authorization"),
        REQUEST.replace(b"Proxy-Connection", b"Content-Length"),
        b"CONNECT petrovich.ru:443 HTTP/1.1\r\nX: " + b"x" * gateway._HEADER_LIMIT + b"\r\n\r\n",
    ],
)
async def test_refusal_before_dns(network, request_bytes):
    reader, writer = asyncio.StreamReader(limit=gateway._HEADER_LIMIT), Writer()
    reader.feed_data(request_bytes)
    await gateway._serve(reader, writer)
    assert writer.closed and writer.data.startswith(b"HTTP/1.1 403")
    assert b"petrovich" not in writer.data
    for mock in network:
        mock.assert_not_awaited()


@pytest.mark.parametrize(
    "ip",
    [
        "0.0.0.0",
        "127.0.0.1",
        "192.168.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "224.0.0.1",
        "169.254.169.254",
        "168.63.129.16",
        "100.100.100.200",
        "240.0.0.1",
        "192.0.0.9",
        "192.88.99.1",
        "198.18.0.1",
        "::1",
        "fe80::1",
        "fc00::1",
        "ff02::1",
        "fec0::1",
        "2001:db8::1",
        "::ffff:93.184.216.34",
        "2002:5db8:d822::1",
        "64:ff9b::a00:1",
        "3fff::1",
    ],
)
async def test_unsafe_dns_answer_invalidates_all(network, ip):
    dns, dial = network
    dns.return_value.append(record(ip))
    with pytest.raises(ValueError):
        await gateway._connect(HOST)
    dial.assert_not_awaited()


async def test_address_is_pinned_without_second_resolution(network):
    dns, dial = network
    dns.return_value = [record("2606:4700:4700::1111")]
    await gateway._connect(HOST)
    dns.assert_awaited_once_with(HOST + ".", 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    dial.assert_awaited_once_with("2606:4700:4700::1111", 443, flags=socket.AI_NUMERICHOST)
    dns.return_value = [record("2606:4700:4700::1111", scope=3)]
    with pytest.raises(ValueError):
        await gateway._connect(HOST)
    assert dial.await_count == 1


async def test_tls_bytes_and_session_shutdown(network, monkeypatch):
    _, dial = network
    remote, upstream = asyncio.StreamReader(), Writer()
    dial.return_value = remote, upstream
    listener = Mock(wait_closed=AsyncMock())
    listener.sockets = [Mock(getsockname=Mock(return_value=("127.0.0.1", 51234)))]
    start = AsyncMock(return_value=listener)
    monkeypatch.setattr(asyncio, "start_server", start)
    monkeypatch.setattr(gateway, "_MAX_CONNECTIONS", 1)
    reader, writer = asyncio.StreamReader(), Writer()
    async with asyncio.timeout(2), gateway.tunnel() as url:
        assert url == "http://127.0.0.1:51234"
        accept, host, port = start.await_args.args
        assert (host, port) == ("127.0.0.1", 0)
        accept(reader, writer)
        extra = Writer()
        accept(asyncio.StreamReader(), extra)
        assert extra.closed
        reader.feed_data(REQUEST)
        await writer.written.wait()
        assert writer.data == b"HTTP/1.1 200 Connection Established\r\n\r\n"
        writer.written.clear()
        dial.assert_awaited_once_with("93.184.216.34", 443, flags=socket.AI_NUMERICHOST)
        reader.feed_data(b"\x16\x03\x01\x00\x01\x00")
        await upstream.written.wait()
        assert upstream.data == b"\x16\x03\x01\x00\x01\x00"
        remote.feed_data(b"\x17\x03\x03\x00\x01\x00")
        await writer.written.wait()
        assert writer.data.endswith(b"\x17\x03\x03\x00\x01\x00")
    assert writer.closed and upstream.closed
    listener.close.assert_called_once()
    listener.wait_closed.assert_awaited_once()


async def test_local_timeouts_and_dns_errors(network, monkeypatch):
    dns, dial = network
    dns.side_effect = socket.gaierror("Не выводить текст исключения")
    for payload in (REQUEST, b"CONNECT "):
        reader, writer = asyncio.StreamReader(), Writer()
        reader.feed_data(payload)
        monkeypatch.setattr(gateway, "_CONNECT_TIMEOUT", 0.01)
        await gateway._serve(reader, writer)
        assert (
            writer.closed
            and writer.data == b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n"
        )
    dns.assert_awaited_once()
    dial.assert_not_awaited()


@pytest.mark.parametrize("idle", (True, False))
async def test_eof_or_idle_after_connect_does_not_inject_http(network, monkeypatch, idle):
    _, dial = network
    reader, writer = asyncio.StreamReader(), Writer()
    remote, upstream = asyncio.StreamReader(), Writer()
    dial.return_value = remote, upstream
    monkeypatch.setattr(gateway, "_IDLE_TIMEOUT", 0.01)
    reader.feed_data(REQUEST)
    if not idle:
        remote.feed_eof()
    async with asyncio.timeout(1):
        await gateway._serve(reader, writer)
    assert upstream.closed and writer.closed and not upstream.data
    assert writer.data == b"HTTP/1.1 200 Connection Established\r\n\r\n"


async def test_aborted_socket_does_not_prevent_cleanup():
    broken, peer = Writer(), Writer()
    broken.wait_closed = AsyncMock(side_effect=ConnectionResetError())
    await gateway._close([broken, peer])
    assert broken.closed and peer.closed
    broken.transport.abort.assert_called_once()
