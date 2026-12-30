# app/infrastructure/sources/cnp/publication.py
"""Реестр CNP. Один проход страницы и проверенные оригиналы по SHA-256."""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote, unquote, urldefrag, urljoin, urlsplit
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

import httpx
from lxml import etree, html

from app.application.source_ports import SourceAccessError, SourceDownload, SourceFormatError
from app.application.supplier_enrichment import supplier_url
from app.domain.cnp import BASE, RETAIL, SPARES
from app.infrastructure import storage
from app.infrastructure.sources import http
from app.infrastructure.sources.price_formats import file_format, inspect_document
from app.infrastructure.sources.santech.parser import SantechParser
from app.infrastructure.sources.santech.rules import dates
from app.settings import Settings

HOSTS = ("www.cnprussia.ru", "cnprussia.ru")
# В отдельных прайсах CNP 279 страниц, больше предела универсального PDF-парсера.
_PDF_LIMIT = 400
_KZ = re.compile(r"\b(?:казахстан\w*|kz)\b", re.I)
_FORMAT = re.compile(r"\b(pdf|xlsx|excel)\b", re.I)
_NUMERIC = re.compile(r"(?<!\d)(\d{1,2})[./-](\d{1,2})[./-](\d{4})(?!\d)")
_ETAG = re.compile(r'"[!#-~]{1,256}"')
Index = dict[str, dict[str, dict[str, str]]]


def _allowed(url: str) -> bool:
    if not supplier_url(url):
        return False
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https"
        and parsed.hostname in HOSTS
        and not re.search(r"[\x00-\x1f\\]", unquote(parsed.path))
    )


def _series(title: str) -> str | None:
    text = title.casefold()
    if "прайс" not in text or _KZ.search(text):
        return None
    if re.search(r"\bзип\b", text):
        return SPARES
    if (
        "cnp" in text
        and "розни" in text
        and ("российская федерация" in text or re.search(r"\bрф\b", text))
        and ("беларусь" in text or re.search(r"\bрб\b", text))
    ):
        return RETAIL
    return None


def _dates(label: str) -> set:
    # В подписи CNP формат может разрывать дату, например «1 ноября excel 2026».
    value = " ".join(_FORMAT.sub(" ", label).split())
    return dates(_NUMERIC.sub(lambda m: f"{m[1]:0>2}.{m[2]:0>2}.{m[3]}", value))


def _entry(anchor: html.HtmlElement, series: str, heading: str) -> tuple[str, str, str]:
    try:
        target = urldefrag(urljoin(BASE, anchor.get("href").strip()))[0]
        url = quote(target, safe=":/?&=%+;,@!$'()*[]")
        filename = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    except ValueError as exc:
        raise SourceFormatError("CNP · неверная ссылка на оригинал") from exc
    if not _allowed(url):
        raise SourceAccessError("CNP · разрешены только HTTPS-ссылки поставщика")
    fmt = Path(filename).suffix[1:].casefold()
    labels = [filename, unquote(anchor.get("download", "")), " ".join(anchor.itertext())]
    formats = {
        "xlsx" if f.lower() == "excel" else f.lower() for s in labels for f in _FORMAT.findall(s)
    }
    if (
        fmt not in {"pdf", "xlsx"}
        or series == SPARES
        and fmt != "xlsx"
        or formats - {fmt}
        or any(_KZ.search(label) for label in labels)
    ):
        raise SourceFormatError("CNP · проверьте формат и регион файла")
    found = set().union(*(_dates(s) for s in labels))
    if series == SPARES:
        found.update(_dates(heading))
    if len(found) != 1:
        raise SourceFormatError("CNP · дата файла отсутствует или противоречит подписи")
    return found.pop().isoformat(), fmt, url


def discover(source: str, errors: dict[str, str] | None = None) -> Index:
    """Отбрасывает неоднозначную серию целиком, не блокируя независимую публикацию."""
    try:
        page = html.document_fromstring(source, parser=html.HTMLParser(no_network=True))
    except (etree.LxmlError, ValueError) as exc:
        raise SourceFormatError("CNP · не удалось прочитать страницу прайсов", 200) from exc
    for node in page.xpath("//template|//script|//style|//*[@hidden or @aria-hidden='true']"):
        if node.getparent() is not None:
            node.drop_tree()
    invalid = {} if errors is None else errors
    invalid.clear()
    result: Index = {}
    for section in page.find_class("price__section"):
        if section.tag != "section":
            continue

        def inside(node: html.HtmlElement, owner: html.HtmlElement = section) -> bool:
            return next(node.iterancestors("section"), None) is owner

        heads = [
            el for el in section.find_class("price__section-head") if el.tag == "h5" and inside(el)
        ]
        if len(heads) != 1:
            continue
        title = " ".join(heads[0].text_content().split())
        key = _series(title)
        if not key or key in invalid:
            continue
        for anchor in section.find_class("card-link"):
            if anchor.tag != "a" or "href" not in anchor.attrib or not inside(anchor):
                continue
            try:
                stamp, fmt, url = _entry(anchor, key, title)
                files = result.setdefault(key, {}).setdefault(stamp, {})
                if files.setdefault(fmt, url) != url:
                    raise SourceFormatError(
                        "CNP · на одну дату указаны разные файлы одного формата"
                    )
            except (SourceAccessError, SourceFormatError) as exc:
                result.pop(key, None)
                invalid[key] = str(exc)
                break
    if not result:
        raise SourceFormatError(
            " / ".join(invalid.values()) or "CNP · нет распознанных публикаций", 200
        )
    return result


class _Session(http.DownloadSession):
    def permitted(self, url: str) -> bool:
        if not _allowed(url):
            raise SourceAccessError("CNP · адрес или переход вне HTTPS-хостов поставщика")
        return super().permitted(url)


def _modified(value: object) -> str | None:
    if not isinstance(value, str) or not re.fullmatch(r"[ -~]{1,80}", value):
        return None
    try:
        return value if parsedate_to_datetime(value).tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None


class Client:
    """Каждый файл получает отдельный дедлайн. Правила robots действуют весь цикл."""

    def __init__(self, settings: Settings, directory: Path):
        self.directory = directory
        self.settings = settings
        self.robots = {}
        self.errors: dict[str, str] = {}
        self.http = http.SupplierHTTP(settings.http_timeout_seconds, settings.upload_max_bytes)
        self.source = {"url": BASE, "adapter": "cnp", "config": {"allowed_hosts": HOSTS}}

    @contextmanager
    def _session(self) -> Iterator[_Session]:
        with httpx.Client(transport=http.PinnedTransport(), trust_env=False) as client:
            session = _Session(self.source, None, self.http.timeout, client, client)
            session.robots = self.robots
            yield session

    def discover(self) -> Index:
        self.errors = {}
        with self._session() as session, session.response(BASE) as (response, _):
            http.require_ok(response)
            data = b"".join(session.chunks(response, min(self.http.max_bytes, 2_000_000)))
        try:
            return discover(data.decode("utf-8-sig"), self.errors)
        except UnicodeDecodeError as exc:
            raise SourceFormatError("CNP · неверная кодировка страницы прайсов", 200) from exc

    def _validate(self, path: Path, fmt: str) -> None:
        if not 0 < path.stat().st_size <= self.http.max_bytes or file_format(path) != fmt:
            raise SourceFormatError("CNP · размер или сигнатура не соответствуют файлу", 200)
        if fmt == "pdf":
            with path.open("rb") as stream:
                stream.seek(max(0, path.stat().st_size - 1024))
                if not stream.read().rstrip().endswith(b"%%EOF"):
                    raise SourceFormatError("CNP · оборванный PDF", 200)
            inspect_document(path, "pdf", _PDF_LIMIT)
            return
        try:
            SantechParser(self.settings).validate_zip(path)
            with ZipFile(path) as archive:
                self.http.check_sheet_metadata(archive)
        except (BadZipFile, ZlibError, etree.LxmlError, RuntimeError, EOFError, KeyError) as exc:
            raise SourceFormatError("CNP · повреждённый архив XLSX", 200) from exc

    def _conditional(self, url: str, fmt: str, previous: dict | None) -> SourceDownload | None:
        # Дату изменения или слабый ETag нельзя считать доказательством идентичности.
        if not isinstance(previous, dict) or previous.get("url") != url:
            return None
        sha, size, etag = (previous.get(k) for k in ("sha256", "size", "etag"))
        if (
            not isinstance(sha, str)
            or not re.fullmatch(r"[0-9a-f]{64}", sha)
            or not isinstance(size, int)
            or not 0 < size <= self.http.max_bytes
            or not isinstance(etag, str)
            or not _ETAG.fullmatch(etag)
            or previous.get("filename") != unquote(urlsplit(url).path.rsplit("/", 1)[-1])
        ):
            return None
        path = self.directory / f"{sha}.{fmt}"
        try:
            received = datetime.fromisoformat(previous.get("received_at", ""))
            if (
                not received.tzinfo
                or not path.is_file()
                or path.stat().st_size != size
                or storage.digest(path) != sha
            ):
                return None
            self._validate(path, fmt)
        except (ValueError, TypeError, OSError):
            return None
        return SourceDownload(url, etag, _modified(previous.get("last_modified")))

    def fetch(self, url: str, fmt: str, previous: dict | None = None) -> dict:
        if fmt not in {"xlsx", "pdf"} or not _allowed(url):
            raise SourceAccessError("CNP · недопустимый формат или адрес")
        filename = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
        if "/" in filename or not filename.lower().endswith("." + fmt):
            raise SourceFormatError("CNP · имя файла не соответствует формату")
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            conditional = self._conditional(url, fmt, previous)
            with (
                self._session() as session,
                session.response(url, conditional) as (response, final),
            ):
                if response.status_code == 304:
                    if (
                        not conditional
                        or not previous
                        or final != url
                        or response.headers.get("etag", conditional.etag) != conditional.etag
                        or self._conditional(url, fmt, previous) != conditional
                    ):
                        raise SourceFormatError(
                            "CNP · ответ 304 без подтверждённого оригинала", 304
                        )
                    return previous.copy()
                http.require_ok(response)
                mime = response.headers.get("content-type", "").split(";")[0].lower().strip()
                if mime in {"text/html", "application/xhtml+xml"}:
                    raise SourceFormatError("CNP · вместо прайса получена страница HTML", 200)
                with NamedTemporaryFile(dir=self.directory, delete=False) as out:
                    temp = Path(out.name)
                try:
                    with temp.open("wb") as stream:
                        for chunk in session.chunks(response, self.http.max_bytes):
                            stream.write(chunk)
                    size = temp.stat().st_size
                    length = response.headers.get("content-length")
                    if (
                        length
                        and response.headers.get("content-encoding", "identity") == "identity"
                        and str(size) != length
                    ):
                        raise SourceFormatError("CNP · получен неполный файл", 200)
                    self._validate(temp, fmt)
                    sha = storage.digest(temp)
                    temp.replace(self.directory / f"{sha}.{fmt}")
                    return dict(
                        url=url,
                        filename=filename,
                        sha256=sha,
                        size=size,
                        etag=response.headers.get("etag"),
                        last_modified=_modified(response.headers.get("last-modified")),
                        received_at=datetime.now(UTC).isoformat(),
                    )
                finally:
                    temp.unlink(missing_ok=True)
        except OSError as exc:
            raise SourceAccessError("CNP · ошибка записи оригинала прайса") from exc
