# app/infrastructure/sources/petrovich_egress.py
"""Локальный CONNECT на время обхода. TLS и проверка сертификата остаются в Chromium."""

import asyncio
import re
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network

_MAX_CONNECTIONS = 32
_HEADER_LIMIT = 16 * 1024
_CONNECT_TIMEOUT = 12
_IDLE_TIMEOUT = 90
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
_GLOBAL_V6 = ip_network("2000::/3")
# Часть специальных сетей считается глобальной в разных версиях ipaddress.
_SPECIAL = tuple(
    map(
        ip_network,
        (
            "168.63.129.16/32",  # служебный адрес Azure
            "192.0.0.0/24",
            "192.31.196.0/24",
            "192.52.193.0/24",
            "192.88.99.0/24",
            "192.175.48.0/24",
            "2001::/23",
            "2001:db8::/32",
            "2002::/16",
            "2620:4f:8000::/48",
            "3fff::/20",
        ),
    )
)


def allowed_host(host: str) -> bool:
    if not host or len(host) > 253 or not host.isascii():
        return False
    host = host.lower()
    return any(
        host == base or host.endswith("." + base) for base in ("petrovich.ru", "p-static.ru")
    ) and all(_LABEL.fullmatch(label) for label in host.split("."))


def _destination(request: bytes) -> str:
    line, *headers = request.removesuffix(b"\r\n\r\n").split(b"\r\n")
    target = re.fullmatch(rb"CONNECT ([A-Za-z0-9.-]+):443 HTTP/1\.1", line)
    if not target or not allowed_host(host := target[1].decode("ascii").lower()):
        raise ValueError
    hosts = []
    for header in headers:
        field = re.fullmatch(rb"([A-Za-z0-9-]+):([\t -~]*)", header)
        if not field or field[1].lower() in (
            b"transfer-encoding",
            b"content-length",
            b"authorization",
            b"proxy-authorization",
        ):
            raise ValueError
        if field[1].lower() == b"host":
            hosts.append(field[2].strip().lower())
    if len(hosts) != 1 or hosts[0] not in (host.encode(), host.encode() + b":443"):
        raise ValueError
    return host


def _public(address: IPv4Address | IPv6Address) -> bool:
    if not address.is_global or address.is_multicast or address.is_reserved:
        return False
    if isinstance(address, IPv6Address) and (
        address.scope_id or address.ipv4_mapped or address.sixtofour or address not in _GLOBAL_V6
    ):
        return False
    return not any(address in network for network in _SPECIAL)


async def _connect(host: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    # Абсолютное имя исключает локальные суффиксы. Один непубличный ответ запрещает весь набор.
    if not allowed_host(host):
        raise ValueError
    records = await asyncio.get_running_loop().getaddrinfo(
        host + ".", 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
    )
    addresses = []
    for family, _, _, _, endpoint in records:
        addr = ip_address(endpoint[0])
        expected = socket.AF_INET if addr.version == 4 else socket.AF_INET6
        if family != expected or not _public(addr):
            raise ValueError
        if family == socket.AF_INET6 and endpoint[3]:
            raise ValueError
        addresses.append(addr)
    if not addresses:
        raise OSError
    pinned = min(addresses, key=lambda addr: addr.version)
    return await asyncio.open_connection(str(pinned), 443, flags=socket.AI_NUMERICHOST)


async def _relay(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    remote: asyncio.StreamReader,
    upstream: asyncio.StreamWriter,
) -> None:
    loop = asyncio.get_running_loop()

    async def copy(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
        while data := await source.read(65536):
            target.write(data)
            await target.drain()
            idle.reschedule(loop.time() + _IDLE_TIMEOUT)

    async with asyncio.timeout(_IDLE_TIMEOUT) as idle:
        tasks = (
            asyncio.create_task(copy(reader, upstream)),
            asyncio.create_task(copy(remote, writer)),
        )
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def _close(streams: list[asyncio.StreamWriter]) -> None:
    for stream in streams:
        stream.close()
    try:
        async with asyncio.timeout(2):
            await asyncio.gather(*(stream.wait_closed() for stream in streams))
    except (OSError, asyncio.CancelledError) as error:
        for stream in streams:
            stream.transport.abort()
        if isinstance(error, asyncio.CancelledError):
            raise


async def _serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    upstream = None
    try:
        async with asyncio.timeout(_CONNECT_TIMEOUT):
            host = _destination(await reader.readuntil(b"\r\n\r\n"))
            remote, upstream = await _connect(host)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
        await _relay(reader, writer, remote, upstream)
    except (ValueError, asyncio.LimitOverrunError, asyncio.IncompleteReadError):
        if upstream is None:
            writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
    except OSError:
        if upstream is None:
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
    finally:
        await _close([writer] if upstream is None else [writer, upstream])


@asynccontextmanager
async def tunnel() -> AsyncIterator[str]:
    """Один слушатель для одной сессии. Завершаем и незакрытые ранее соединения."""
    clients: dict[asyncio.Task, asyncio.StreamWriter] = {}
    stopping = False

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if stopping or len(clients) >= _MAX_CONNECTIONS:
            writer.close()
            return
        task = asyncio.create_task(_serve(reader, writer))
        clients[task] = writer
        task.add_done_callback(clients.pop)

    server = await asyncio.start_server(
        accept, "127.0.0.1", 0, limit=_HEADER_LIMIT, backlog=_MAX_CONNECTIONS
    )
    try:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    finally:
        stopping = True
        server.close()
        for task, writer in clients.items():
            writer.close()
            task.cancel()
        await asyncio.gather(*clients, return_exceptions=True)
        await server.wait_closed()
