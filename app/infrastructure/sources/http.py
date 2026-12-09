# app/infrastructure/sources/http.py
"""Получение прайсов из разрешённых публичных источников и сессий поставщика."""

import ipaddress
import logging
import re
import shutil
import socket
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from email.message import Message
from email.utils import parsedate_to_datetime
from itertools import chain
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import unquote, unquote_plus, urldefrag, urljoin, urlsplit
from urllib.robotparser import RobotFileParser
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

import httpx
from lxml import etree

from app.application.source_ports import (
    BrowserUnavailable,
    SourceAccessError,
    SourceCredentials,
    SourceDownload,
    SourceFormatError,
)
from app.application.supplier_connections import robots_policy
from app.application.supplier_enrichment import supplier_origin, supplier_url
from app.application.supplier_profiles import VI_EXPORT, VI_HOST
from app.infrastructure.sources.auth.registry import adapter_for
from app.infrastructure.sources.auth.vseinstrumenti import ASSET_HOST, CAPTCHA_HOSTS
from app.infrastructure.sources.http_auth import (
    challenge_present,
    document,
    login_form,
    login_present,
)
from app.infrastructure.sources.price_formats import file_format, inspect_document
from app.infrastructure.sources.publication import (
    Candidate,
    PriceLinkMissing,
    PriceSeries,
    Section,
    latest,
    listing,
)
from app.infrastructure.sources.publication import find_link as find_link
from app.infrastructure.sources.santech.rules import LINK_TEXT, dates
from app.infrastructure.storage import safe_name

_AGENT = "ProcurementPriceControl/1.0"
_HTML_TYPES = {"text/html", "application/xhtml+xml"}
_HTML_BYTES = 2_000_000
_REDIRECTIONS = {301, 302, 303, 307, 308}
_WORKBOOK_MEMBERS = {"[Content_Types].xml", "xl/workbook.xml"}
_SHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def public_access_log(record: logging.LogRecord) -> bool:
    """Исключает адреса запросов кабинета и подписанные ссылки из access log HTTPX."""
    return not (
        isinstance(record.args, tuple)
        and any(
            isinstance(arg, httpx.URL)
            and arg.host in {VI_HOST, VI_EXPORT, ASSET_HOST, *CAPTCHA_HOSTS}
            for arg in record.args
        )
    )


logging.getLogger("httpx").addFilter(public_access_log)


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


class PinnedTransport(httpx.BaseTransport):
    """Фиксирует публичный IP, оставляя логический URL для проверки TLS и cookies."""

    def __init__(self) -> None:
        self.transport = httpx.HTTPTransport(
            limits=httpx.Limits(max_keepalive_connections=0), trust_env=False
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        address = public_ip(
            host, request.url.port or (443 if request.url.scheme == "https" else 80)
        )
        pinned = httpx.Request(
            request.method,
            request.url.copy_with(host=address),
            headers=request.headers,
            stream=request.stream,
            extensions={**request.extensions, "sni_hostname": host},
        )
        return self.transport.handle_request(pinned)

    def close(self) -> None:
        self.transport.close()


def require_ok(response: httpx.Response) -> None:
    status = response.status_code
    if status != 200:
        reason = {401: "Ошибка авторизации", 403: "Доступ запрещён", 404: "Прайс не найден"}
        message = (
            f"{reason[status]} · HTTP {status}"
            if status in reason
            else f"Поставщик вернул HTTP {status}"
        )
        raise SourceAccessError(message, status)


def limited_chunks(response: httpx.Response, limit: int) -> Iterator[bytes]:
    length = response.headers.get("content-length", "")
    if length.isascii() and length.isdigit() and (len(length) > 18 or int(length) > limit):
        raise SourceAccessError(
            "Ответ поставщика превышает допустимый размер", response.status_code
        )
    size = 0
    for chunk in response.iter_bytes(65536):
        size += len(chunk)
        if size > limit:
            raise SourceAccessError(
                "Ответ поставщика превышает допустимый размер", response.status_code
            )
        yield chunk


class DownloadSession:
    def __init__(
        self,
        source: dict,
        credentials: SourceCredentials | None,
        timeout: int,
        public: httpx.Client,
        private: httpx.Client,
        *,
        allow_url: Callable[[str], bool] | None = None,
    ) -> None:
        self.allow_url = allow_url
        self.public = public
        self.private = private
        self.credentials = credentials
        self.origin = supplier_origin(source["url"])
        self.adapter = adapter_for(source["url"]) if credentials else None
        self.hosts = set(source["config"].get("allowed_hosts", []))
        self.source_id = source.get("id")
        self.exempt_hosts = robots_policy(source["config"])[1]
        self.logged_exceptions = set()
        self.robots = {}
        self.basic = None
        self.timeout = timeout
        self.deadline = monotonic() + timeout * 2

    def time_left(self) -> float:
        left = self.deadline - monotonic()
        if left <= 0:
            raise SourceAccessError("Истекло время ожидания ответа поставщика")
        return min(left, self.timeout)

    def permitted(self, url: str) -> bool:
        if (
            not supplier_url(url)
            or urlsplit(url).hostname not in self.hosts
            or (self.allow_url is not None and not self.allow_url(url))
        ):
            raise SourceAccessError("Хост источника или перенаправления не разрешён")
        return self.credentials is not None and supplier_origin(url) == self.origin

    def export_cookies(self, url: str) -> str:
        """Оставляет cookies разрешённого HTTPS-адреса, исключая реквизиты входа."""
        secrets = (self.credentials.username, self.credentials.password)
        if any(value and value in unquote_plus(url) for value in secrets):
            raise SourceAccessError("Адрес выгрузки содержит учётные данные")
        eligible = self.private.build_request("GET", url).headers.get("Cookie", "")
        cookies = []
        for item in eligible.split(";"):
            name, sep, value = item.strip().partition("=")
            if (
                sep
                and name.lower() not in {"password", "login", "username", "email"}
                and not any(secret and secret in unquote_plus(value) for secret in secrets)
            ):
                cookies.append(name + "=" + value)
        return "; ".join(cookies)

    @contextmanager
    def response(
        self,
        url: str,
        conditional: SourceDownload | None = None,
        *,
        fields: dict | None = None,
        form_url: str | None = None,
        robots: bool = False,
        head: bool = False,
        browser_method: str | None = None,
        body: bytes | None = None,
        browser_headers: dict | None = None,
        embedded: bool = False,
    ) -> Iterator[tuple[httpx.Response, str]]:
        for _ in range(6):
            trusted = self.permitted(url)
            if self.adapter and (
                urlsplit(url).scheme != "https" or urlsplit(url).hostname not in self.adapter.HOSTS
            ):
                raise SourceAccessError("Адрес вне разрешённых HTTPS-хостов кабинета")
            if embedded:
                # Этот режим не имеет доступа к приватному клиенту кабинета.
                if (
                    self.credentials is not None
                    or self.allow_url is None
                    or self.origin != supplier_origin(url)
                    or self.origin[1] not in CAPTCHA_HOSTS
                    or self.hosts != {self.origin[1]}
                    or browser_method not in {"GET", "POST"}
                ):
                    raise SourceAccessError(
                        "Запрос iframe выходит за пределы его изолированной сессии"
                    )
            elif browser_method and (
                not trusted
                or browser_method not in {"GET", "POST"}
                or (browser_method == "POST" and not (self.adapter and self.adapter.safe_post(url)))
            ):
                raise SourceAccessError("Запрос кабинета выходит за пределы разрешённого входа")
            if fields is not None and not trusted:
                raise SourceAccessError("Авторизация на другом домене не поддерживается")
            if not robots:
                self.check_robots(url)
            headers = {"User-Agent": _AGENT, "Accept-Encoding": "identity"}
            if fields is not None and form_url:
                form_origin = urlsplit(form_url)
                headers["Origin"] = f"{form_origin.scheme}://{form_origin.netloc}"
                headers["Referer"] = form_url
            if conditional and url == conditional.url and fields is None:
                if conditional.etag:
                    headers["If-None-Match"] = conditional.etag
                if conditional.last_modified:
                    headers["If-Modified-Since"] = conditional.last_modified
            if browser_headers and trusted:
                headers.update(
                    {
                        k: v
                        for k, v in browser_headers.items()
                        if k.lower()
                        in {
                            "accept",
                            "content-type",
                            "x-csrf-token",
                            "x-xsrf-token",
                            "x-requested-with",
                            "authorization",
                        }
                    }
                )
            if embedded:
                headers.update(
                    {
                        k: v
                        for k, v in (browser_headers or {}).items()
                        if k.lower() in {"accept", "content-type", "referer", "origin"}
                    }
                )
            if browser_method == "POST" and not embedded:
                headers["Origin"] = f"https://{self.origin[1]}"
                headers["Referer"] = form_url or headers["Origin"] + "/"
            if self.adapter and not trusted:
                headers["Cookie"] = self.export_cookies(url)
            client = self.private if trusted or self.adapter else self.public
            try:
                with client.stream(
                    browser_method or ("HEAD" if head else "POST" if fields is not None else "GET"),
                    url,
                    headers=headers,
                    data=fields,
                    content=body,
                    auth=self.basic if trusted else None,
                    timeout=self.time_left(),
                ) as response:
                    if browser_method and response.status_code in _REDIRECTIONS:
                        yield response, url
                        return
                    if self.adapter and urlsplit(url).hostname not in self.adapter.HOSTS:
                        raise SourceAccessError("Перенаправление кабинета вне разрешённых доменов")
                    if response.status_code in _REDIRECTIONS:
                        location = response.headers.get("location")
                        if not location:
                            raise SourceAccessError(
                                "Перенаправление без адреса", response.status_code
                            )
                        if response.status_code not in {307, 308}:
                            fields = None
                        url = urldefrag(urljoin(url, location))[0]
                        continue
                    if (
                        response.status_code == 401
                        and trusted
                        and self.basic is None
                        and not self.adapter
                    ):
                        challenge = response.headers.get("www-authenticate", "")
                        if re.search(r"(?:^|,)\s*basic\b", challenge, re.I):
                            self.basic = httpx.BasicAuth(
                                self.credentials.username, self.credentials.password
                            )
                            continue
                        if challenge:
                            raise SourceAccessError(
                                "Авторизация данного сайта не поддерживается", 401
                            )
                    yield response, url
                    return
            except httpx.TimeoutException:
                raise SourceAccessError("Истекло время ожидания ответа поставщика") from None
            except (httpx.HTTPError, httpx.InvalidURL):
                raise SourceAccessError("Ошибка соединения с поставщиком") from None
        raise SourceAccessError("Превышено допустимое число перенаправлений")

    def chunks(self, response: httpx.Response, limit: int) -> Iterator[bytes]:
        for chunk in limited_chunks(response, limit):
            self.time_left()
            yield chunk

    def modified(self, url: str):
        with self.response(url, head=True) as (response, _):
            value = response.headers.get("last-modified")
            if value and response.status_code == 200:
                try:
                    return parsedate_to_datetime(value).timestamp()
                except (ValueError, OverflowError, OSError):
                    pass
        return None

    def check_robots(self, url: str) -> None:
        host = urlsplit(url).hostname
        if host in self.exempt_hosts:
            if host not in self.logged_exceptions:
                logging.getLogger(__name__).warning(
                    "Применено исключение robots.txt: источник=%s хост=%s", self.source_id, host
                )
                self.logged_exceptions.add(host)
            return
        origin = supplier_origin(url)
        if origin not in self.robots:
            with self.response(urljoin(url, "/robots.txt"), robots=True) as (response, _):
                if response.status_code in {404, 410}:
                    self.robots[origin] = None
                    return
                if response.status_code != 200:
                    raise SourceAccessError(
                        f"Чтение robots.txt ({host}): HTTP {response.status_code}",
                        response.status_code,
                    )
                body = b"".join(self.chunks(response, 512_000))
            rules = RobotFileParser()
            rules.parse(body.decode("utf-8", errors="replace").splitlines())
            self.robots[origin] = rules
        rules = self.robots[origin]
        if rules is not None and not rules.can_fetch(_AGENT, url):
            raise SourceAccessError("Путь закрыт правилами robots.txt поставщика")


@dataclass(frozen=True, slots=True)
class Publication:
    body: bytes
    file: SourceDownload


class SupplierHTTP:
    def __init__(
        self,
        timeout: int,
        max_bytes: int,
        decrypt: Callable[[str, str], SourceCredentials] | None = None,
        validate_zip: Callable[[Path], None] | None = None,
        *,
        renderer=None,
        pdf_pages: int = 200,
        login_gate=None,
    ) -> None:
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.decrypt = decrypt
        self.validate_zip = validate_zip
        self.renderer = renderer
        self.pdf_pages = pdf_pages
        self.login_gate = login_gate

    def download(self, source: dict, path: Path, previous: SourceDownload | None) -> SourceDownload:
        url = source["url"]
        credentials = None
        if source.get("auth_required"):
            if not url.startswith("https://"):
                raise SourceAccessError("Для авторизации поставщика нужен адрес HTTPS")
            if not self.decrypt or not source.get("auth_credentials_encrypted"):
                raise SourceAccessError("Для источника не сохранены учётные данные")
            credentials = self.decrypt(url, source["auth_credentials_encrypted"])
        with (
            httpx.Client(transport=PinnedTransport(), trust_env=False) as public,
            httpx.Client(transport=PinnedTransport(), trust_env=False) as private,
            TemporaryDirectory() as directory,
        ):
            session = DownloadSession(source, credentials, self.timeout, public, private)
            if session.adapter:
                return self.cabinet_price(session, source, path, previous)
            return self.resolve_price(session, source, path, previous, Path(directory))

    def cabinet_price(
        self, session: DownloadSession, source: dict, path: Path, previous: SourceDownload | None
    ) -> SourceDownload:
        """Проверяет политику сайта до ввода реквизитов и фактический XLSX после входа."""
        url = source["url"]
        session.check_robots(url)
        if not self.renderer or not self.login_gate:
            raise BrowserUnavailable("Браузер кабинета недоступен")
        adapter = session.adapter

        def allow_asset(target: str) -> bool:
            return adapter.asset_url(target) and not adapter.contains_credentials(
                target, session.credentials
            )

        # Для статики отдельные cookies, строгий robots.txt и только проверенный HTTPS-хост.
        assets = DownloadSession(
            {
                "id": source.get("id"),
                "url": f"https://{adapter.ASSET_HOST}/",
                "config": {"allowed_hosts": [adapter.ASSET_HOST]},
            },
            None,
            session.timeout,
            session.public,
            session.public,
            allow_url=allow_asset,
        )
        assets.deadline = session.deadline
        with (
            self.login_gate.session(url) as attempt,
            httpx.Client(transport=PinnedTransport(), trust_env=False) as captcha_client,
        ):
            # Cookies виджета живут в отдельном клиенте только в течение этой попытки.
            captcha_sessions = {}
            for host in adapter.CAPTCHA_HOSTS:
                captcha = DownloadSession(
                    {"url": f"https://{host}/", "config": {"allowed_hosts": [host]}},
                    None,
                    session.timeout,
                    captcha_client,
                    captcha_client,
                    allow_url=lambda dest: (
                        adapter.captcha_url(dest)
                        and not adapter.contains_credentials(dest, session.credentials)
                    ),
                )
                captcha.deadline = session.deadline
                captcha_sessions[host] = captcha
            target = self.renderer.authenticated_link(
                session,
                assets=assets,
                captcha_sessions=captcha_sessions,
                login_url=adapter.LOGIN_URL,
                publication=url,
                before_submit=attempt,
            )
            try:
                result = self.fetch(session, target, path, previous, "xlsx")
            except (SourceAccessError, SourceFormatError) as err:
                raise type(err)("Скачивание прайса: " + str(err), err.http_status) from None
            if isinstance(result, Publication) or (
                not result.not_modified and not (result.filename or "").lower().endswith(".xlsx")
            ):
                path.unlink(missing_ok=True)
                raise SourceFormatError("Скачивание прайса: кабинет не вернул файл XLSX", 200)
            if urlsplit(result.url).query:
                result = replace(
                    result,
                    url=urlsplit(result.url)._replace(query="", fragment="").geturl(),
                    etag=None,
                    last_modified=None,
                )
            return result

    def resolve_price(self, session, source, path, previous, directory) -> SourceDownload:
        rules = source["config"].get("auth_form") or {}
        if session.credentials and rules.get("login_path"):
            login_url = urljoin(source["url"], rules["login_path"])
            with session.response(login_url) as (response, origin):
                require_ok(response)
                body = b"".join(session.chunks(response, _HTML_BYTES))
            self.sign_in(session, Publication(body, SourceDownload(origin)), rules)
            signed_in = True
        else:
            signed_in = False
        rule = source["config"].get("link_text") or (
            LINK_TEXT if source["adapter"] == "santech" else ""
        )
        series = PriceSeries(source.get("name", ""), rule, source.get("full_catalog", False))
        pending = deque([Section(source["url"])])
        seen = set()
        files = []
        published_on = None
        while pending or files:
            selected = not pending
            section = Section(source["url"])
            target = path
            if selected:
                chosen = latest(files, session.modified)
                url, published_on = chosen.url, chosen.day
                if chosen.download and chosen.download.not_modified:
                    return replace(chosen.download, published_on=published_on)
                if chosen.local_file:
                    with chosen.local_file.open("rb") as stream:
                        extension = file_format(stream.read(65536))
                    filename = self.validate_file(chosen.local_file, extension, chosen.filename)
                    shutil.copyfile(chosen.local_file, path)
                    return replace(
                        chosen.download or SourceDownload(url),
                        filename=filename,
                        published_on=published_on,
                    )
                files.clear()
            else:
                section = pending.popleft()
                url = section.url
                if url != source["url"]:
                    target = directory / uuid4().hex
            if url in seen:
                continue
            if not selected and len(seen) >= 8:
                raise SourceFormatError(
                    "Превышен предел поиска страниц прайса. Укажите страницу публикации", 200
                )
            seen.add(url)
            result = self.fetch(session, url, target, previous, source["kind"])
            if isinstance(result, SourceDownload):
                if target != path:
                    label = f"{section.label} {result.filename or unquote(urlsplit(result.url).path.rsplit('/', 1)[-1])}"
                    rank = series.rank(label)
                    if rank is not None and series.identifies(label):
                        files.append(
                            Candidate(
                                result.url,
                                max(dates(section.label), default=None),
                                (*rank, 1, 0, 1),
                                local_file=target,
                                filename=result.filename,
                                download=result,
                            )
                        )
                    continue
                return replace(result, published_on=published_on)
            page = document(result.body)
            if source["kind"] == "xlsx":
                links = self.publication_links(
                    session, result, page, replace(series, section=section.label), directory
                )
                files.extend(links.files)
                for child in links.pages:
                    if (
                        (child.thematic or not files)
                        and child.url not in seen
                        and all(other.url != child.url for other in pending)
                    ):
                        if len(seen) + len(pending) >= 8:
                            raise SourceFormatError(
                                "Превышен предел поиска страниц прайса. Укажите страницу публикации",
                                200,
                            )
                        pending.append(child)
                gated = (login_present(page) or challenge_present(page)) and not (
                    links.files or any(child.thematic for child in links.pages)
                )
                if (files or pending) and not gated:
                    continue
            if login_present(page) or challenge_present(page):
                if signed_in:
                    raise SourceAccessError(
                        "Ошибка авторизации: поставщик снова показал форму входа", 200
                    )
                self.sign_in(session, result, rules)
                signed_in = True
                seen.clear()
                files.clear()
                pending.clear()
                pending.append(Section(source["url"]))
                continue
            if source["kind"] == "web":
                path.write_bytes(result.body)
                return result.file
            if selected:
                raise SourceFormatError("Вместо файла получена HTML-страница", 200)
        raise PriceLinkMissing("Ссылка на прайс не найдена", 200)

    def publication_links(self, session, result, page, series, directory):
        links = listing(page, result.file.url, series, hosts=session.hosts)
        if not self.renderer or not page.xpath("//script[@src or text()] | //*[@onclick]"):
            return links
        dynamic = self.renderer.dynamic_listing(page)
        if not dynamic and (
            links.files or ((login_present(page) or challenge_present(page)) and not links.pages)
        ):
            return links
        try:
            return self.renderer.discover(session, result, series, links, directory, self.max_bytes)
        except BrowserUnavailable:
            fallback = listing(page, result.file.url, series, hosts=session.hosts, actions=True)
            if (
                self.renderer.scripted_listing(page)
                or not (links.files or links.pages)
                or (fallback.files and latest(fallback.files, session.modified).action)
            ):
                raise
            return links

    def sign_in(self, session, publication: Publication, rules: dict) -> None:
        if not session.credentials or not session.permitted(publication.file.url):
            raise SourceAccessError(
                "Требуется авторизация поставщика"
                if not session.credentials
                else "Авторизация на другом домене не поддерживается",
                200,
            )
        form = login_form(
            document(publication.body), publication.file.url, session.credentials, rules
        )
        with session.response(form.url, fields=form.fields, form_url=publication.file.url) as (
            response,
            _,
        ):
            require_ok(response)

    def fetch(self, session, url, path, previous, kind) -> SourceDownload | Publication:
        with session.response(url, previous) as (response, origin):
            if response.status_code == 304:
                if (
                    not previous
                    or origin != previous.url
                    or not (previous.etag or previous.last_modified)
                ):
                    raise SourceAccessError("HTTP 304 без ранее принятого файла", 304)
                return SourceDownload(origin, previous.etag, previous.last_modified, True)
            if session.adapter and response.status_code != 200:
                raise session.adapter.http_failure(response.status_code, "GET", origin, "download")
            require_ok(response)
            file = SourceDownload(
                origin, response.headers.get("etag"), response.headers.get("last-modified")
            )
            content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            chunks = session.chunks(response, self.max_bytes)
            head = next(chunks, b"")
            if head.lstrip(b"\xef\xbb\xbf \r\n\t").startswith(b"<") or (
                content_type in _HTML_TYPES and not head.startswith((b"PK", b"%PDF-", b"\xd0\xcf"))
            ):
                body = bytearray()
                limit = self.max_bytes if kind == "web" else _HTML_BYTES
                for part in chain((head,), chunks):
                    if len(body) + len(part) > limit:
                        raise SourceAccessError("Ответ поставщика превышает допустимый размер", 200)
                    body.extend(part)
                return Publication(bytes(body), file)
            try:
                extension = file_format(head) if kind == "xlsx" else None
            except SourceFormatError:
                extension = None
            if not extension:
                raise SourceFormatError(
                    "Получен неподдерживаемый Content-Type или формат прайс-листа", 200
                )
            try:
                with path.open("wb") as stream:
                    stream.write(head)
                    for chunk in chunks:
                        stream.write(chunk)
                attachment = Message()
                attachment["Content-Disposition"] = response.headers.get("content-disposition", "")
                filename = attachment.get_filename() or unquote(
                    urlsplit(origin).path.rsplit("/", 1)[-1]
                )
                filename = self.validate_file(path, extension, filename)
            except (SourceFormatError, SourceAccessError):
                path.unlink(missing_ok=True)
                raise
            return replace(file, filename=filename)

    def validate_file(self, path, extension, name):
        if extension == "xlsx":
            self.check_workbook(path)
        else:
            inspect_document(path, extension, self.pdf_pages)
        if not name.lower().endswith("." + extension):
            name = (name or "price") + "." + extension
        return safe_name(name)

    def check_workbook(self, path: Path) -> None:
        try:
            if self.validate_zip:
                self.validate_zip(path)
            with ZipFile(path) as archive:
                if not _WORKBOOK_MEMBERS <= set(archive.namelist()):
                    raise SourceFormatError("В ответе отсутствует книга XLSX", 200)
                self.check_sheet_metadata(archive)
        except (BadZipFile, SourceFormatError, etree.LxmlError) as error:
            path.unlink(missing_ok=True)
            raise SourceFormatError(
                "Получен повреждённый или неподдерживаемый XLSX", 200
            ) from error

    def check_sheet_metadata(self, archive: ZipFile) -> None:
        workbook = archive.getinfo("xl/workbook.xml")
        if workbook.file_size <= self.max_bytes:
            with archive.open(workbook) as stream:
                nodes = etree.iterparse(
                    stream,
                    events=("start",),
                    no_network=True,
                    load_dtd=False,
                    resolve_entities=False,
                )
                root = next(nodes, (None, None))[1]
                if (
                    root is not None
                    and root.tag == _SHEET_NS + "workbook"
                    and any(element.tag == _SHEET_NS + "sheet" for _, element in nodes)
                ):
                    return
        raise SourceFormatError("В книге XLSX отсутствует описание листов", 200)
