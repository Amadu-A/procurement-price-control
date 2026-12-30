# app/infrastructure/sources/ridan/publication.py
"""Реестр Ридан. Один проход страницы, проверка байтов и ограниченный разбор ZIP."""

import asyncio
import re
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import sleep
from unicodedata import normalize
from urllib.parse import quote, unquote, urldefrag, urljoin, urlsplit
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

import httpx
from lxml import etree, html

from app.application.source_ports import (
    SourceAccessError,
    SourceConnectionResult,
    SourceFormatError,
)
from app.application.supplier_enrichment import supplier_url
from app.domain.ridan import BASE
from app.infrastructure.sources import http
from app.infrastructure.sources.price_formats import file_format, inspect_document
from app.infrastructure.sources.santech.rules import dates
from app.settings import Settings

HOSTS = ("ridan.ru", "www.ridan.ru")
_BOOK_MEMBERS = {"[Content_Types].xml", "xl/workbook.xml"}
_FORMATS = {"xlsx", "pdf", "xls", "zip"}
_PROFILES = {
    "тепловая автоматика": (
        ("cottage", r"коттеджн\w* автоматик"),
        ("pumps", r"насосн\w* оборудован"),
        ("rf", r"преобразовател\w* частот"),
        ("thermal_zip", r"прайс.*(?:ридан|ridan).*\bzip\b"),
        ("thermal_pdf", r"прайс.*(?:ридан|ridan).*\bpdf\b"),
    ),
    "холодильная техника": (
        ("cross_pl01", r"кросс.*\bpl\s*01\b"),
        ("cross_pl40", r"кросс.*\bpl\s*40\b"),
        ("commercial", r"компонент\w* коммерческ\w* холодильн"),
        ("controls", r"электронн\w* систем\w* управлен"),
        ("scroll", r"спиральн\w* компрессор"),
        ("piston_r", r"поршнев\w* компрессор\w* сери\w* r\b"),
        ("industrial_cold", r"промышленн\w* холодильн\w* компонент"),
        ("bphe", r"паян\w* пластинчат\w* теплообменник|\bbphe\b"),
        ("mche", r"микроканальн|\bmche\b"),
    ),
    "промышленная автоматика": (
        ("ic", r"кратк\w* прайс.*\bic\b"),
        ("kits", r"комплект\w* кипиа"),
    ),
    "теплый пол и снеготаяние": (
        ("floor_heat", r"прайс.*(?:ридан|ridan)|кабельн\w* систем\w* обогрева"),
    ),
}
_ZIP_ERRORS = (BadZipFile, ZlibError, EOFError, KeyError, ValueError, RuntimeError, etree.LxmlError)


def _safe(url: str) -> None:
    if (
        not supplier_url(url)
        or urlsplit(url).scheme != "https"
        or urlsplit(url).hostname not in HOSTS
        or re.search(r"[\x00-\x1f\\]", unquote(url))
    ):
        raise SourceAccessError("Ридан · разрешены только HTTPS-ссылки поставщика")


def _text(node: html.HtmlElement) -> str:
    return " ".join(" ".join(node.itertext()).split())


def _file_date(filename: str) -> str | None:
    """Метка имени хранится отдельно и никогда не подменяет дату из документа."""
    m = re.search(r"(?<!\d)(\d\d)[_.-]?(\d\d)[_.-]?(20\d\d)(?!\d)", filename)
    if not m:
        return None
    try:
        return datetime.strptime("".join(m.groups()), "%d%m%Y").date().isoformat()
    except ValueError:
        return None


def _series(section: str, title: str, url: str) -> str:
    text = title.casefold().replace("ё", "е")
    name = section.casefold().replace("ё", "е")
    if (
        name == "холодильная техника"
        and "кросс" in text
        and not re.search(r"\bpl\s*(?:01|40)\b", text)
    ):
        return "unknown"
    if name == "тепловая автоматика" and not re.search(r"\b(?:pdf|zip)\b", text):
        text += f" {Path(urlsplit(url).path).suffix.lower()}"
    if name in {"тепловая автоматика", "теплый пол и снеготаяние"} and re.search(
        r"прайс.*(?:ридан|ridan)", text
    ):
        unknown = re.sub(
            r'прайс(?:[- ]лист)?|ридан|ridan|обновление|(?:\b[сc]\b|\bот\b)|\b(?:pdf|zip)\b|[\d\s/,().«»"–-]',
            "",
            text,
        )
        if unknown and not re.search(r"коттеджн|насосн|кабельн|преобразовател", text):
            return "unknown"
    return next(
        (key for key, pattern in _PROFILES.get(name, ()) if re.search(pattern, text)), "unknown"
    )


def discover(source: str, base: str = BASE) -> list[dict]:
    _safe(base)
    try:
        page = html.document_fromstring(source, parser=html.HTMLParser(no_network=True))
    except (etree.LxmlError, ValueError) as exc:
        raise SourceFormatError("Ридан · не удалось прочитать страницу прайсов", 200) from exc
    for junk in page.xpath("//template|//script|//style"):
        if junk.getparent() is not None:
            junk.drop_tree()
    entries = {}
    for block in page.xpath(
        "//*[starts-with(translate(@id,'PRICEGROUPID','pricegroupid'),'price-group-id-')]"
    ):
        section_id = block.get("id").lower().removeprefix("price-group-id-")
        heads = block.xpath(
            ".//*[self::h1 or self::h2 or self::h3 or self::h4 or self::h5 or self::h6]"
        )
        section = _text(heads[0]) if heads else ""
        if not section or not section_id:
            raise SourceFormatError("Ридан · изменена структура раздела", 200)
        for anchor in block.xpath(".//a[@href]"):
            href = anchor.get("href").strip()
            if not href or href.startswith("#"):
                continue
            try:
                target = urldefrag(urljoin(base, href))[0]
                url = quote(target, safe=":/?&=%+;,@!$'()*[]")
            except ValueError as exc:
                raise SourceFormatError("Ридан · некорректная ссылка", 200) from exc
            _safe(url)
            title = _text(anchor)
            stamps = dates(title)
            if len(stamps) > 1:
                raise SourceFormatError("Ридан · неоднозначная дата в подписи", 200)
            stamp = stamps.pop().isoformat() if stamps else None
            key = _series(section, title, url)
            item = {
                "key": key,
                "title": title,
                "section": section,
                "section_id": section_id,
                "url": url,
                "stamp": stamp,
            }
            if old := entries.get(url):
                if old["key"] != "unknown" and key != "unknown" and old["key"] != key:
                    raise SourceFormatError("Ридан · одна ссылка у разных серий", 200)
                if old["stamp"] and stamp and old["stamp"] != stamp:
                    raise SourceFormatError("Ридан · одна ссылка с разными датами", 200)
                if old["key"] != "unknown" or key == "unknown":
                    old["stamp"] = old["stamp"] or stamp
                    continue
                item["stamp"] = stamp or old["stamp"]
            entries[url] = item
    if not entries:
        raise SourceFormatError("Ридан · не найдены публикации", 200)
    return list(entries.values())


def _check_entries(archive: ZipFile, cap: int, ratio: int) -> int:
    names = set()
    total = 0
    if not 0 < len(archive.filelist) <= 2048:
        raise SourceFormatError("Ридан · недопустимое число вложений", 200)
    for entry in archive.infolist():
        path = normalize("NFKC", entry.orig_filename).rstrip("/").casefold()
        parts = path.split("/")
        kind = stat.S_IFMT(entry.external_attr >> 16)
        if (
            entry.flag_bits & 1
            or path in names
            or any(p in {"", ".", ".."} or p.endswith((" ", ".")) for p in parts)
            or re.search(r"[:\\\x00-\x1f]", path)
            or kind not in (0, stat.S_IFDIR, stat.S_IFREG)
            or entry.external_attr & 0x400
            or (entry.is_dir() and entry.file_size)
            or path.endswith(("vbaproject.bin", ".zip", ".xlsm"))
            or path.startswith(("xl/externallinks/", "xl/embeddings/"))
        ):
            raise SourceFormatError("Ридан · небезопасное вложение или коллизия путей ZIP", 200)
        names.add(path)
        total += entry.file_size
        if total > cap or entry.file_size > max(1, entry.compress_size) * ratio:
            raise SourceFormatError("Ридан · превышены ограничения распаковки ZIP", 200)
    if archive.testzip() is not None:
        raise SourceFormatError("Ридан · не совпала CRC вложения", 200)
    return total


def _check_xlsx(archive: ZipFile, supplier: http.SupplierHTTP) -> None:
    if not _BOOK_MEMBERS <= set(archive.namelist()) or not any(
        name.startswith("xl/worksheets/") and name.endswith(".xml") for name in archive.namelist()
    ):
        raise SourceFormatError("Ридан · неполная книга XLSX", 200)
    supplier.check_sheet_metadata(archive)


def _validated(
    path: Path, supplier: http.SupplierHTTP, cap: int, ratio: int
) -> dict[str, bytes] | None:
    try:
        with ZipFile(path) as archive:
            remaining = cap - _check_entries(archive, cap, ratio)
            if _BOOK_MEMBERS.intersection(archive.namelist()):
                _check_xlsx(archive, supplier)
                return None
            members = {}
            for info in archive.infolist():
                if info.is_dir():
                    continue
                if (
                    not info.filename.lower().endswith(".xlsx")
                    or info.file_size > supplier.max_bytes
                    or len(members) >= 64
                ):
                    raise SourceFormatError("Ридан · неожиданный объект в комплекте Excel", 200)
                content = archive.read(info)
                if not content.startswith(b"PK\x03\x04"):
                    raise SourceFormatError("Ридан · неверная сигнатура вложения XLSX", 200)
                with ZipFile(BytesIO(content)) as nested:
                    remaining -= _check_entries(nested, remaining, ratio)
                    _check_xlsx(nested, supplier)
                members[info.filename] = content
            if not members:
                raise SourceFormatError("Ридан · нет книг в архиве", 200)
            return members
    except SourceFormatError:
        raise
    except _ZIP_ERRORS as exc:
        raise SourceFormatError("Ридан · повреждён архив или книга", 200) from exc


def books(path: Path) -> dict[str, bytes]:
    """Распаковка только в память, одна глубина и общий бюджет на XML всех книг."""
    bundle = _validated(path, http.SupplierHTTP(1, 64 * 1024**2), 256 * 1024**2, 150)
    if bundle is None:
        raise SourceFormatError("Ридан · ожидался комплект книг", 200)
    return bundle


class _Session(http.DownloadSession):
    def permitted(self, url: str) -> bool:
        _safe(url)
        return super().permitted(url)


class Client:
    """Последовательный GET с независимым дедлайном файла. Доверяем только SHA байтов."""

    def __init__(self, settings: Settings, directory: Path):
        self.directory = directory
        self.settings = settings
        self.http = http.SupplierHTTP(settings.http_timeout_seconds, settings.upload_max_bytes)
        self.source = {"url": BASE, "adapter": "ridan", "config": {"allowed_hosts": HOSTS}}
        self.robots = {}
        self.attempts = []

    @contextmanager
    def _session(self) -> Iterator[_Session]:
        with httpx.Client(transport=http.PinnedTransport(), trust_env=False) as client:
            session = _Session(self.source, None, self.http.timeout, client, client)
            session.robots = self.robots
            yield session

    def _attempt[T](self, operation: Callable[[], T]) -> T:
        self.attempts = []
        for i in range(2):
            try:
                return operation()
            except SourceAccessError as exc:
                self.attempts.append(
                    {"status": exc.http_status, "error": str(exc), "retry_after": exc.retry_after}
                )
                if i or not exc.temporary or exc.retry_after > self.http.timeout:
                    raise
                sleep(max(1, exc.retry_after))
        raise AssertionError

    def _list(self) -> list[dict]:
        with self._session() as session, session.response(BASE) as (response, final):
            http.require_ok(response)
            data = b"".join(session.chunks(response, min(self.http.max_bytes, 2_000_000)))
        try:
            return discover(data.decode("utf-8-sig"), final)
        except UnicodeDecodeError as exc:
            raise SourceFormatError("Ридан · некорректная кодировка страницы", 200) from exc

    def discover(self) -> list[dict]:
        return self._attempt(self._list)

    async def probe(self) -> SourceConnectionResult:
        """Проверка реестра не получает товарные файлы и не изменяет принятую редакцию."""
        try:
            entries = await asyncio.to_thread(self.discover)
        except (SourceAccessError, SourceFormatError) as exc:
            return SourceConnectionResult(False, exc.http_status, str(exc))
        groups = len({entry["section_id"] for entry in entries})
        return SourceConnectionResult(
            True, 200, filename=f"Разделов {groups} · публикаций {len(entries)}"
        )

    def _format(self, path: Path) -> str:
        fmt = file_format(path)
        if fmt == "xlsx":
            bundle = _validated(
                path,
                self.http,
                self.settings.upload_zip_max_bytes,
                self.settings.upload_zip_max_ratio,
            )
            return "zip" if bundle else "xlsx"
        if fmt == "pdf":
            with path.open("rb") as stream:
                stream.seek(max(0, path.stat().st_size - 1024))
                if not stream.read().rstrip().endswith(b"%%EOF"):
                    raise SourceFormatError("Ридан · оборванный PDF", 200)
        if fmt not in ("pdf", "xls"):
            raise SourceFormatError("Ридан · формат не поддерживается", 200)
        inspect_document(path, fmt, 400)
        return fmt

    def _download(self, entry: dict) -> dict:
        url = entry["url"]
        _safe(url)
        with self._session() as session, session.response(url) as (response, final):
            http.require_ok(response)
            _safe(final)
            mime = response.headers.get("content-type", "").split(";")[0].strip().lower()
            if mime in ("text/html", "application/xhtml+xml"):
                raise SourceFormatError("Ридан · вместо прайса получен HTML", 200)
            filename = unquote(urlsplit(final).path.rsplit("/", 1)[-1])
            if not filename or "/" in filename or filename in (".", ".."):
                raise SourceFormatError("Ридан · неверное имя документа", 200)
            self.directory.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=self.directory, delete=False) as stream:
                path = Path(stream.name)
            try:
                digest = sha256()
                with path.open("wb") as stream:
                    for part in session.chunks(response, self.http.max_bytes):
                        stream.write(part)
                        digest.update(part)
                size = path.stat().st_size
                length = response.headers.get("content-length")
                if not size or (
                    length
                    and response.headers.get("content-encoding", "identity") == "identity"
                    and str(size) != length
                ):
                    raise SourceFormatError("Ридан · получен неполный файл", 200)
                fmt = self._format(path)
                declared = Path(filename).suffix[1:].lower()
                if declared in _FORMATS and fmt != declared and {declared, fmt} != {"xlsx", "xls"}:
                    raise SourceFormatError("Ридан · содержимое не соответствует имени", 200)
                sha = digest.hexdigest()
                path.replace(self.directory / f"{sha}.{fmt}")
                return dict(
                    entry,
                    final_url=final,
                    filename=filename,
                    filename_date=_file_date(filename),
                    format=fmt,
                    sha256=sha,
                    size=size,
                    http_status=200,
                    content_type=mime,
                    etag=response.headers.get("etag"),
                    last_modified=response.headers.get("last-modified"),
                    received_at=datetime.now(UTC).isoformat(),
                    attempts=len(self.attempts) + 1,
                    retries=list(self.attempts),
                )
            finally:
                path.unlink(missing_ok=True)

    def fetch(self, entry: dict) -> dict:
        try:
            return self._attempt(lambda: self._download(entry))
        except OSError as exc:
            raise SourceAccessError("Ридан · ошибка записи оригинала") from exc
