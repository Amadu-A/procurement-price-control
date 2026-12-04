# app/infrastructure/sources/http.py
"""Получение данных только с явно разрешённых публичных ресурсов."""

import ipaddress
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from lxml import etree, html

from app.application.source_ports import SourceAccessError, SourceDownload, SourceFormatError
from app.application.supplier_enrichment import supplier_url
from app.infrastructure.sources.santech.rules import LINK_TEXT, key

_AGENT = "ProcurementPriceControl/1.0"
_EXCEL_TYPES = {
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/octet-stream",
    "application/zip",
    "application/vnd.ms-excel",
}


def public_ip(host: str, port: int) -> str:
    try:
        addresses = {
            ipaddress.ip_address(address[4][0])
            for address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        }
    except socket.gaierror as error:
        raise SourceAccessError("Не удалось разрешить имя поставщика") from error
    if not addresses or any(
        not addr.is_global
        or addr.is_multicast
        or addr.is_reserved
        or getattr(addr, "ipv4_mapped", None) is not None
        for addr in addresses
    ):
        raise SourceAccessError("Адрес назначения не является публичным")
    return str(sorted(addresses, key=lambda addr: (addr.version, int(addr)))[0])


def find_link(body: bytes, url: str, text_rule: str) -> str:
    try:
        document = html.document_fromstring(body, parser=html.HTMLParser(no_network=True))
    except etree.LxmlError as error:
        raise SourceFormatError("Не удалось прочитать страницу публикации") from error
    links = {
        address
        for anchor in document.xpath("//a[@href]")
        if key(text_rule) in key(anchor.text_content())
        if (address := supplier_url(urljoin(url, anchor.get("href"))))
        if urlsplit(address).path.lower().endswith(".xlsx")
    }
    if len(links) != 1:
        raise SourceFormatError(
            "Ссылка на прайс не найдена" if not links else "Найдены разные ссылки на прайс"
        )
    return links.pop()


class SupplierHTTP:
    def __init__(self, timeout: int, max_bytes: int) -> None:
        self.timeout = timeout
        self.max_bytes = max_bytes

    @contextmanager
    def response(
        self,
        url: str,
        hosts: set[str],
        conditional: SourceDownload | None = None,
        *,
        robots: bool = False,
    ) -> Iterator[tuple[httpx.Response, str]]:
        for _ in range(5):
            parts = urlsplit(url)
            host = parts.hostname
            if not supplier_url(url) or host not in hosts:
                raise SourceAccessError("Хост источника или перенаправления не разрешён")
            port = 443 if parts.scheme == "https" else 80
            address = public_ip(host, port)
            if not robots:
                self.check_robots(url, hosts)
            pinned = httpx.URL(url).copy_with(host=address)
            headers = {"Host": parts.netloc, "User-Agent": _AGENT, "Accept-Encoding": "identity"}
            if conditional and url == conditional.url:
                if conditional.etag:
                    headers["If-None-Match"] = conditional.etag
                if conditional.last_modified:
                    headers["If-Modified-Since"] = conditional.last_modified
            try:
                with (
                    httpx.Client(timeout=self.timeout, trust_env=False) as client,
                    client.stream(
                        "GET",
                        pinned,
                        headers=headers,
                        extensions={"sni_hostname": host},
                    ) as response,
                ):
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location:
                            raise SourceAccessError("Перенаправление без адреса")
                        url = urljoin(url, location)
                        continue
                    yield response, url
                    return
            except httpx.TimeoutException as error:
                raise SourceAccessError("Истекло время ожидания ответа поставщика") from error
            except httpx.HTTPError as error:
                raise SourceAccessError(f"Ошибка соединения ({type(error).__name__})") from error
        raise SourceAccessError("Превышено допустимое число перенаправлений")

    def check_robots(self, url: str, hosts: set[str]) -> None:
        robots_url = urljoin(url, "/robots.txt")
        with self.response(robots_url, hosts, robots=True) as (response, _):
            if response.status_code in {404, 410}:
                return
            self.require_ok(response)
            body = b"".join(self.chunks(response, 512_000))
        parser = RobotFileParser()
        parser.parse(body.decode("utf-8", errors="replace").splitlines())
        if not parser.can_fetch(_AGENT, url):
            raise SourceAccessError("Путь закрыт правилами robots.txt поставщика")

    @staticmethod
    def require_ok(response: httpx.Response) -> None:
        if response.status_code != 200:
            raise SourceAccessError(f"Поставщик вернул HTTP {response.status_code}")

    @staticmethod
    def chunks(response: httpx.Response, limit: int) -> Iterator[bytes]:
        length = response.headers.get("content-length", "")
        if length.isdigit() and int(length) > limit:
            raise SourceAccessError("Ответ поставщика превышает допустимый размер")
        size = 0
        for chunk in response.iter_bytes(65536):
            size += len(chunk)
            if size > limit:
                raise SourceAccessError("Ответ поставщика превышает допустимый размер")
            yield chunk

    def download(
        self,
        source: dict,
        path: Path,
        previous: SourceDownload | None,
    ) -> SourceDownload:
        config = source["config"]
        url = source["url"]
        hosts = set(config.get("allowed_hosts", []))
        if source["kind"] == "xlsx" and not urlsplit(url).path.lower().endswith(".xlsx"):
            with self.response(url, hosts) as (response, origin):
                self.require_ok(response)
                body = b"".join(self.chunks(response, 2_000_000))
            rule = LINK_TEXT if source["adapter"] == "santech" else config.get("link_text", "")
            url = find_link(body, origin, rule)
        with self.response(url, hosts, previous) as (response, origin):
            if response.status_code == 304:
                if previous is None or origin != previous.url:
                    raise SourceAccessError("HTTP 304 без ранее принятого файла")
                return SourceDownload(origin, previous.etag, previous.last_modified, True)
            self.require_ok(response)
            content_type = response.headers.get("content-type", "").split(";", 1)[0]
            allowed = (
                _EXCEL_TYPES if source["kind"] == "xlsx" else {"text/html", "application/xhtml+xml"}
            )
            if content_type not in allowed:
                raise SourceFormatError("Получен неподдерживаемый Content-Type")
            with path.open("wb") as stream:
                for chunk in self.chunks(response, self.max_bytes):
                    stream.write(chunk)
            return SourceDownload(
                origin,
                response.headers.get("etag"),
                response.headers.get("last-modified"),
            )
