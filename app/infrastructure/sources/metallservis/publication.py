# app/infrastructure/sources/metallservis/publication.py
"""Общий московский прайс МЕТАЛЛСЕРВИС. Проверка страницы, ZIP и состава книг."""

import asyncio
import re
import stat
from datetime import UTC, date, datetime
from fnmatch import fnmatchcase
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import sleep
from unicodedata import normalize
from urllib.parse import unquote, urldefrag, urljoin, urlsplit
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo
from zlib import error as ZlibError

import httpx
from lxml import etree, html

from app.application.source_ports import (
    SourceAccessError,
    SourceConnectionResult,
    SourceFormatError,
)
from app.application.supplier_enrichment import supplier_origin, supplier_url
from app.domain.metallservis import BASE
from app.infrastructure.sources import http
from app.settings import Settings

HOSTS = ("mc.ru", "www.mc.ru")
_PAGE = urlsplit(BASE).path
_ARCHIVE = "/prices/metserv.zip"
_FALLBACK = urljoin(BASE, _ARCHIVE)
_OLE = bytes.fromhex("D0CF11E0A1B11AE1")
_HIDDEN = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", re.I)


def _check(url: str, *paths: str) -> None:
    if not supplier_url(url):
        raise SourceAccessError("МЕТАЛЛСЕРВИС · некорректный адрес")
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.hostname not in HOSTS
        or parts.path not in paths
        or re.search(r"[\x00-\x1f\\]", unquote(url))
    ):
        raise SourceAccessError("МЕТАЛЛСЕРВИС · адрес вне московского прайса")


def _text(node: html.HtmlElement) -> str:
    return " ".join(" ".join(node.itertext()).split())


def _stamp(header: html.HtmlElement) -> str:
    # Москва в списке других городов ещё не означает выбора региона Москва.
    for menu in header.xpath(".//ul|.//select|.//*[@data-appdropdown]"):
        menu.drop_tree()
    text = _text(header)
    if not re.search(r"\bМосква\b", text, re.I):
        raise SourceFormatError("МЕТАЛЛСЕРВИС · не подтверждён регион Москва", 200)
    if not re.search(r"\bс (?:уч[её]том )?НДС\b", text, re.I) or re.search(
        r"\bбез НДС\b|\bНДС не\b|\bне (?:включая|включён|учитывая) НДС", text, re.I
    ):
        raise SourceFormatError("МЕТАЛЛСЕРВИС · не подтверждено включение НДС", 200)
    if re.search(r"\b(?:USD|EUR|CNY|евро|доллар\w*|юан\w*|у\. ?е\.)|[$€¥]", text, re.I):
        raise SourceFormatError("МЕТАЛЛСЕРВИС · валюта страницы отличается от RUB", 200)
    dates = set(re.findall(r"\b(\d{2})\.(\d{2})\.(\d{4}|\d{2})\b", text))
    try:
        ((day, month, year),) = dates
        return date(int(year) + (2000 if len(year) == 2 else 0), int(month), int(day)).isoformat()
    except ValueError as exc:
        raise SourceFormatError("МЕТАЛЛСЕРВИС · не определена дата страницы", 200) from exc


def discover(source: str, base: str = BASE) -> dict:
    """Ссылки на отдельные категории, элементы меню и комментарии не являются источниками."""
    _check(base, _PAGE, _PAGE + "/")
    try:
        page = html.document_fromstring(
            source, parser=html.HTMLParser(no_network=True, remove_comments=True)
        )
    except (etree.LxmlError, ValueError) as exc:
        raise SourceFormatError(
            "МЕТАЛЛСЕРВИС · не удалось прочитать страницу прайсов", 200
        ) from exc
    for node in page.xpath(
        "//template|//script|//style|//noscript|//*[@hidden or @disabled or @aria-hidden='true' "
        "or @aria-disabled='true' or @style or @class]"
    ):
        if node.getparent() is not None and (
            node.tag in {"template", "script", "style", "noscript"}
            or {"hidden", "disabled"}.intersection(node.attrib)
            or node.get("aria-hidden") == "true"
            or node.get("aria-disabled") == "true"
            or {"hidden", "d-none", "disabled"}.intersection(node.classes)
            or _HIDDEN.search(node.get("style", ""))
        ):
            node.drop_tree()
    urls = {}
    stamps = set()
    for block in page.find_class("pagePrice"):
        for listing in block.find_class("pagePriceList"):
            for item in listing.xpath("self::ul/li"):
                if not re.search(r"\bОбщий прайс по фирме\b", _text(item), re.I):
                    continue
                headers = block.find_class("PriceHeader")
                if len(headers) != 1:
                    raise SourceFormatError("МЕТАЛЛСЕРВИС · не определена шапка страницы", 200)
                stamps.add(_stamp(headers[0]))
                for link in item.xpath(".//a[@href]"):
                    try:
                        url = urldefrag(urljoin(base, link.get("href").strip()))[0]
                    except ValueError as exc:
                        raise SourceFormatError("МЕТАЛЛСЕРВИС · некорректная ссылка", 200) from exc
                    if urlsplit(url).path == _ARCHIVE:
                        _check(url, _ARCHIVE)
                        urls[url] = "download" in link.attrib or urls.get(url, False)
    if not urls or len(stamps) != 1:
        raise SourceFormatError("МЕТАЛЛСЕРВИС · не найден общий московский прайс", 200)
    links = sorted(urls, key=urls.get, reverse=True)
    return dict(url=links[0], links=links, stamp=stamps.pop(), region="Москва", vat_mode="included")


def _member_name(info: ZipInfo) -> str:
    name = normalize("NFKC", info.orig_filename).removesuffix("/").casefold()
    mode = stat.S_IFMT(info.external_attr >> 16)
    if (
        re.search(r"[:\\\x00-\x1f]", name)
        or any(p in {"", ".", ".."} or p.endswith((" ", ".")) for p in name.split("/"))
        or info.flag_bits & 1
        or mode not in (0, stat.S_IFDIR if info.is_dir() else stat.S_IFREG)
        or info.external_attr & 0x400
        or info.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
        or (info.is_dir() and info.file_size)
    ):
        raise SourceFormatError("МЕТАЛЛСЕРВИС · небезопасное вложение ZIP", 200)
    return name


def unpack(data: bytes, settings: Settings) -> dict[str, bytes]:
    """Распаковка только в память, без перехода по ссылкам и без запуска кода книг."""
    if len(data) > settings.upload_max_bytes or not data.startswith(b"PK\x03\x04"):
        raise SourceFormatError("МЕТАЛЛСЕРВИС · ожидался архив ZIP допустимого размера", 200)
    # Ограничиваем число записей до выделения объектов ZipInfo.
    maximum = settings.upload_max_sheets * 2
    if data.count(b"PK\x01\x02") > maximum:
        raise SourceFormatError("МЕТАЛЛСЕРВИС · слишком много вложений ZIP", 200)
    books = {}
    paths = set()
    total = 0
    filename = "metserv.zip"
    try:
        with ZipFile(BytesIO(data)) as archive:
            for info in archive.infolist():
                key = _member_name(info)
                filename = info.filename
                if key in paths:
                    raise SourceFormatError(f"{filename} · повтор пути в ZIP", 200)
                paths.add(key)
                if info.is_dir():
                    continue
                if not key.endswith(".xls") or len(books) >= settings.upload_max_sheets:
                    raise SourceFormatError(f"{filename} · неожиданный состав ZIP", 200)
                total += info.file_size
                if (
                    total > settings.upload_zip_max_bytes
                    or info.file_size > settings.upload_max_bytes
                    or info.file_size > max(1, info.compress_size) * settings.upload_zip_max_ratio
                ):
                    raise SourceFormatError(f"{filename} · превышен лимит распаковки", 200)
                # Чтение до конца проверяет CRC каждого вложения.
                content = archive.read(info)
                if not content.startswith(_OLE) or len(content) != info.file_size:
                    raise SourceFormatError(f"{filename} · не получена книга XLS", 200)
                books[filename] = content
    except SourceFormatError:
        raise
    except (BadZipFile, ZlibError, EOFError, ValueError, RuntimeError) as exc:
        raise SourceFormatError(f"{filename} · повреждён архив или не совпала CRC", 200) from exc
    if not books:
        raise SourceFormatError("МЕТАЛЛСЕРВИС · нет книг в ZIP", 200)
    return books


def _rules(body: bytes) -> list[tuple[str, bool]]:
    """Сохраняем исходные пути. RobotFileParser теряет знак вопроса у правила /?."""
    common, specific = [], []
    agents = set()
    started = False
    product = http._AGENT.partition("/")[0].casefold()
    for line in body.decode("utf-8-sig", errors="replace").splitlines():
        field, _, value = line.partition("#")[0].partition(":")
        field, value = field.strip().casefold(), value.strip()
        if field == "user-agent":
            if started:
                agents.clear()
                started = False
            agents.add(value.casefold())
        elif agents and field in {"disallow", "allow"}:
            started = True
            if value:
                rule = value, field == "allow"
                if product in agents:
                    specific.append(rule)
                elif "*" in agents:
                    common.append(rule)
    return specific or common


def _allowed(rules: list[tuple[str, bool]] | None, url: str) -> bool:
    """Учитываем wildcard и конечный $, знак вопроса разделяет путь и параметры."""
    parts = urlsplit(url)
    target = parts.path + ("?" + parts.query if parts.query else "")
    match = (0, True)
    for rule, allow in rules or ():
        pattern = unquote(rule).replace("[", "[[]").replace("?", "[?]")
        pattern = pattern[:-1] if pattern.endswith("$") else pattern + "*"
        if fnmatchcase(target, pattern) or fnmatchcase(unquote(target), pattern):
            match = max(match, (len(rule), allow))
    return match[1]


class _Session(http.DownloadSession):
    """Фиксированные пути для каждого типа запроса, включая все редиректы."""

    paths: tuple[str, ...]

    def permitted(self, url: str) -> bool:
        _check(url, *self.paths)
        return super().permitted(url)

    def _read_rules(self, url: str) -> list[tuple[str, bool]]:
        requested = self.paths
        self.paths = ("/robots.txt",)
        try:
            with self.response(urljoin(url, "/robots.txt"), robots=True) as (response, _):
                if response.status_code in {404, 410}:
                    return []
                http.require_ok(response)
                return _rules(b"".join(self.chunks(response, 512_000)))
        finally:
            self.paths = requested

    def check_robots(self, url: str) -> None:
        origin = supplier_origin(url)
        if origin not in self.robots:
            self.robots[origin] = self._read_rules(url)
        if not _allowed(self.robots[origin], url):
            raise SourceAccessError("Путь закрыт правилами robots.txt поставщика")


class _Client:
    def __init__(self, settings: Settings, source: dict | None):
        self.settings = settings
        self.source = source or {"url": BASE}
        self.requests = 0
        self.retries = []
        self.robots = {}

    def _count(self, request: httpx.Request) -> None:
        self.requests += 1

    def _get(self, url: str, *, page: bool) -> tuple[bytes, dict]:
        config = {"allowed_hosts": HOSTS, **(self.source.get("config") or {})}
        source = dict(self.source, config=config)
        timeout = self.settings.http_timeout_seconds
        limit = self.settings.upload_max_bytes
        if page:
            limit = min(limit, 2_000_000)
        with httpx.Client(
            transport=http.PinnedTransport(),
            trust_env=False,
            event_hooks={"request": [self._count]},
        ) as client:
            session = _Session(source, None, timeout, client, client)
            session.paths = (_PAGE, _PAGE + "/") if page else (_ARCHIVE,)
            session.robots = self.robots
            with session.response(url) as (response, final):
                http.require_ok(response)
                if not page:
                    mime = (
                        response.headers.get("content-type", "").partition(";")[0].strip().lower()
                    )
                    if mime in ("text/html", "application/xhtml+xml"):
                        raise SourceFormatError("МЕТАЛЛСЕРВИС · вместо ZIP получен HTML", 200)
                data = b"".join(session.chunks(response, limit))
                length = response.headers.get("content-length")
                if not data or (
                    length
                    and response.headers.get("content-encoding", "identity") == "identity"
                    and length != str(len(data))
                ):
                    raise SourceFormatError("МЕТАЛЛСЕРВИС · получен неполный ответ", 200)
                return data, dict(
                    url=url,
                    final_url=final,
                    received_at=datetime.now(UTC).isoformat(),
                    etag=response.headers.get("etag"),
                    last_modified=response.headers.get("last-modified"),
                    http_status=response.status_code,
                    sha256=sha256(data).hexdigest(),
                    size=len(data),
                )

    def _fetch(self, url: str, *, page: bool) -> tuple[bytes, dict]:
        try:
            return self._get(url, page=page)
        except SourceAccessError as exc:
            fallback = not page and url != _FALLBACK
            if not (exc.temporary or (fallback and exc.http_status in (404, 410))):
                raise
            if exc.retry_after > self.settings.http_timeout_seconds:
                raise
            self.retries.append(dict(url=url, status=exc.http_status, reason=str(exc)))
            if exc.temporary:
                sleep(max(1, exc.retry_after))
            if fallback and exc.http_status != 429:
                url = _FALLBACK
            return self._get(url, page=page)

    def listing(self) -> dict:
        url = self.source["url"]
        _check(url, _PAGE, _PAGE + "/")
        data, meta = self._fetch(url, page=True)
        try:
            source = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                source = data.decode("cp1251")
            except UnicodeDecodeError as exc:
                raise SourceFormatError(
                    "МЕТАЛЛСЕРВИС · неизвестная кодировка страницы", 200
                ) from exc
        entry = discover(source, meta["final_url"])
        # Выбираем разрешённую опубликованную кнопку до первого GET архива.
        for link in entry["links"]:
            if _allowed(self.robots.get(supplier_origin(link)), link):
                return dict(
                    entry,
                    download_url=entry["url"],
                    url=link,
                    **{f"page_{k}": v for k, v in meta.items()},
                )
        raise SourceAccessError("Общий прайс закрыт правилами robots.txt поставщика")

    def save(self, path: Path) -> dict:
        listing = self.listing()
        data, meta = self._fetch(listing["url"], page=False)
        books = unpack(data, self.settings)
        members = {
            key: dict(sha256=sha256(value).hexdigest(), size=len(value))
            for key, value in books.items()
        }
        target = NamedTemporaryFile(dir=path.parent, delete=False)
        temporary = Path(target.name)
        try:
            with target:
                target.write(data)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        return dict(
            listing | meta,
            requests=self.requests,
            downloads=1,
            retries=self.retries,
            members=members,
            filename="metserv.zip",
            format="zip",
        )


async def download(settings: Settings, source: dict, path: Path) -> dict:
    """Запрашивает архив без условных GET даже при неизменных версии ссылки и дате."""
    try:
        return await asyncio.to_thread(_Client(settings, source).save, path)
    except OSError as exc:
        raise SourceAccessError("МЕТАЛЛСЕРВИС · ошибка сохранения оригинала") from exc


async def probe(settings: Settings, source: dict | None = None) -> SourceConnectionResult:
    """Проверка подключения загружает только страницу списка прайсов."""
    try:
        entry = await asyncio.to_thread(_Client(settings, source).listing)
    except (SourceAccessError, SourceFormatError) as exc:
        return SourceConnectionResult(False, exc.http_status, str(exc))
    return SourceConnectionResult(
        True, 200, filename="Москва · metserv.zip", published_on=date.fromisoformat(entry["stamp"])
    )
