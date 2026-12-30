# app/infrastructure/sources/kipa_web.py
"""Обнаружение и получение одной редакции четырёх книг насосов КИПА."""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urldefrag, urljoin, urlsplit
from zipfile import BadZipFile
from zlib import error as ZlibError

import httpx

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.application.supplier_enrichment import supplier_url
from app.domain.kipa import HOSTS, PARTS, URL
from app.infrastructure import storage
from app.infrastructure.sources import http
from app.infrastructure.sources.http_auth import document
from app.infrastructure.sources.santech.parser import SantechParser
from app.settings import Settings

_SERIES = {**PARTS, "MNV": "МНВ и МНВН"}
_FILE = re.compile(
    r"/assets/docs/price_KIPA_(" + "|".join(PARTS) + r")_(\d{4}-\d+)\.xlsx", re.I | re.ASCII
)
_XLSX_TYPES = {
    "",
    "application/octet-stream",
    "binary/octet-stream",
    "application/zip",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def _public_request(record: logging.LogRecord) -> bool:
    """Параметры подписанных ссылок нужны для получения файла, но не для журнала."""
    return not (
        isinstance(record.args, tuple)
        and any(
            isinstance(arg, httpx.URL) and arg.host in HOSTS and arg.query for arg in record.args
        )
    )


logging.getLogger("httpx").addFilter(_public_request)


def _allowed(url: str) -> bool:
    if not supplier_url(url):
        return False
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.netloc.lower() in HOSTS


def _failure(label: str, error: SourceAccessError) -> SourceAccessError:
    return SourceAccessError(
        f"{label} · {error}",
        error.http_status,
        temporary=error.temporary,
        retry_after=error.retry_after,
    )


def _check_size(response: httpx.Response, size: int, kind: str) -> None:
    length = response.headers.get("content-length")
    if not size or (
        length
        and response.headers.get("content-encoding", "identity").lower() == "identity"
        and str(size) != length
    ):
        raise SourceFormatError(f"Пустой или неполный ответ КИПА ({kind})", 200)


def select_links(body: bytes, base_url: str) -> dict:
    """Выбирает комплект только из DOM раздела каталогов, без привязки к вёрстке."""
    if not _allowed(base_url):
        raise SourceAccessError("КИПА · недопустимый адрес страницы документации")
    found = {code: {} for code in _SERIES}
    issues = []
    editions = set()
    for anchor in document(body).xpath('//details[@data-category="catalogs"]//a[@href]'):
        try:
            url = urldefrag(urljoin(base_url, anchor.get("href").strip()))[0]
            match = _FILE.fullmatch(urlsplit(url).path)
        except ValueError:
            issues.append("некорректная ссылка в каталогах")
            continue
        if not match:
            continue
        code, edition = match[1].upper(), match[2]
        if not _allowed(url):
            issues.append(f"{code} · недопустимый адрес файла {match[0]}")
            continue
        title = " ".join(" ".join(anchor.itertext()).split())
        expected = rf"\bнасосы КИПА сери[ий] {re.escape(_SERIES[code])}\s*\({edition}\)"
        if not re.search(expected, title, re.I):
            issues.append(f"{code} · подпись не подтверждает серию и редакцию {edition}")
        found[code].setdefault(url, {"url": url, "title": title})
        editions.add(edition)
    for code, candidates in found.items():
        if not candidates:
            issues.append(f"{code} · нет ссылки")
        elif len(candidates) > 1:
            issues.append(f"{code} · несколько разных ссылок")
    if len(editions) > 1:
        issues.append("обнаружены разные редакции")
    if issues:
        links = ", ".join(url.partition("?")[0] for group in found.values() for url in group)
        reason = " / ".join(dict.fromkeys(issues))
        raise SourceFormatError(f"КИПА · {reason}. Найдены ссылки · {links or 'нет'}"[:1000], 200)
    return {
        "url": base_url,
        "edition": editions.pop(),
        "files": {code: next(iter(group.values())) for code, group in found.items()},
    }


class _Session(http.DownloadSession):
    def permitted(self, url: str) -> bool:
        if not _allowed(url):
            raise SourceAccessError("КИПА · адрес или переход вне HTTPS-хостов поставщика")
        return super().permitted(url)

    def check_robots(self, url: str) -> None:
        try:
            super().check_robots(url)
        except SourceAccessError as error:
            raise _failure(urljoin(url, "/robots.txt"), error) from error


class KipaWeb:
    """Проверка соединения читает только страницу. Обновление читает и все четыре книги."""

    def __init__(self, websites: http.SupplierHTTP, settings: Settings) -> None:
        self.http = websites
        self.settings = settings

    @contextmanager
    def _get(
        self, source: dict, url: str, robots: dict
    ) -> Iterator[tuple[_Session, httpx.Response, str]]:
        # Дедлайн отдельный для каждого документа. Правила robots общие для одного обхода.
        with httpx.Client(transport=http.PinnedTransport(), trust_env=False) as client:
            session = _Session(source, None, self.http.timeout, client, client)
            session.robots = robots
            for attempt in range(2):
                with session.response(url) as (response, final):
                    if response.status_code == 304:
                        if attempt == 0:
                            continue
                        raise SourceAccessError("HTTP 304 без локального оригинала", 304)
                    http.require_ok(response)
                    yield session, response, final
                    return

    def _listing(self, source: dict, robots: dict) -> dict:
        if source.get("url") != URL or source.get("auth_required"):
            raise SourceAccessError("КИПА · требуется открытая страница документации")
        with self._get(source, source["url"], robots) as (session, response, final):
            body = b"".join(session.chunks(response, min(self.http.max_bytes, 2_000_000)))
            _check_size(response, len(body), "страница документации")
        return select_links(body, final)

    async def discover(self, source: dict, *, robots: dict | None = None) -> dict:
        try:
            return await asyncio.to_thread(self._listing, source, {} if robots is None else robots)
        except SourceAccessError as error:
            raise _failure(f"КИПА · {URL}", error) from error

    def _book(self, source: dict, url: str, robots: dict, path: Path, limit: int) -> dict:
        with self._get(source, url, robots) as (session, response, final):
            mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if mime not in _XLSX_TYPES:
                raise SourceFormatError("Тип ответа не соответствует XLSX", 200)
            with path.open("xb") as target:
                for chunk in session.chunks(response, limit):
                    if not target.tell() and not chunk.startswith(b"PK\x03\x04"):
                        raise SourceFormatError("Вместо XLSX получен другой документ", 200)
                    target.write(chunk)
                size = target.tell()
            _check_size(response, size, "XLSX")
        try:
            if self.http.validate_zip is None:
                SantechParser(self.settings).validate_zip(path)
            self.http.check_workbook(path)
        except (BadZipFile, ZlibError, RuntimeError, EOFError, KeyError) as error:
            raise SourceFormatError("Повреждённый архив XLSX", 200) from error
        return {
            "filename": urlsplit(url).path.rsplit("/", 1)[-1],
            "final_url": final,
            "size": size,
            "sha256": storage.digest(path),
        }

    async def download(
        self, source: dict, directory: Path, progress: Callable[..., Awaitable[None]]
    ) -> dict:
        robots = {}
        manifest = await self.discover(source, robots=robots)
        files = manifest["files"]
        seen = {}
        remaining = min(self.http.max_bytes, self.settings.upload_max_bytes)
        directory.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=directory) as staging:
            for index, (code, info) in enumerate(files.items()):
                await progress(
                    stage=f"КИПА · получение {code}",
                    series=code,
                    processed_rows=index,
                    total_rows=len(files),
                )
                url = info["url"]
                label = f"КИПА · {code} · {url.partition('?')[0]}"
                try:
                    path = Path(staging) / f"{code}.xlsx"
                    info.update(
                        await asyncio.to_thread(self._book, source, url, robots, path, remaining)
                    )
                    remaining -= info["size"]
                    duplicate = seen.setdefault(info["sha256"], code)
                    if duplicate != code:
                        raise SourceFormatError(f"Файл дублирует книгу {duplicate}", 200)
                except SourceAccessError as error:
                    raise _failure(label, error) from error
                except SourceFormatError as error:
                    raise SourceFormatError(f"{label} · {error}", error.http_status) from error
            for code in files:
                (Path(staging) / f"{code}.xlsx").replace(directory / f"{code}.xlsx")
        return manifest
