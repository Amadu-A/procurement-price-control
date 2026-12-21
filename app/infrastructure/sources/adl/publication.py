# app/infrastructure/sources/adl/publication.py
"""Реестр АДЛ, сопоставление серий и загрузка только новых публикаций."""

import asyncio
import re
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Protocol
from unicodedata import normalize
from urllib.parse import quote, unquote, urldefrag, urljoin, urlsplit
from uuid import UUID

import httpx
from lxml import etree, html

from app.application.source_ports import (
    SourceAccessError,
    SourceConnectionResult,
    SourceFormatError,
)
from app.application.supplier_enrichment import supplier_url
from app.infrastructure import storage
from app.infrastructure.sources import http
from app.infrastructure.sources.price_formats import file_format

BASE = "https://adl.ru/price/"
_HOSTS = {"adl.ru", "www.adl.ru"}
_SPECIAL = "специальные предложения"
_BOOK = re.compile(r"/files/([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})/[^/]+", re.I)
_HIDDEN = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", re.I)


def _clean(value: str) -> str:
    return " ".join(normalize("NFC", value).split())


def _name(value: str) -> str:
    return _clean(re.sub(r"""[«»„“”"'‘’]""", "", value)).casefold()


def _campaign(title: str) -> str:
    # Пространство promo зарезервировано для раздела «Специальные предложения».
    text = _clean(title).casefold()
    return "promo/" + re.sub(r"""[«„“"']\s*([^«»„“”"']+?)\s*[»“”"']""", r"«\1»", text)


def _allowed(url: str) -> bool:
    if not supplier_url(url):
        return False
    parsed = urlsplit(url)
    return parsed.scheme == "https" and parsed.hostname in _HOSTS


def _visible(source: str) -> html.HtmlElement:
    try:
        page = html.document_fromstring(source, parser=html.HTMLParser(no_network=True))
    except (etree.LxmlError, ValueError) as error:
        raise SourceFormatError("Не удалось прочитать страницу прайсов АДЛ", 200) from error
    for node in page.xpath(
        "//*[self::script or self::style or self::template or self::noscript or @hidden or "
        "@disabled or @aria-hidden or @style or @class]"
    ):
        if node.getparent() is None:
            continue
        if (
            node.tag in {"script", "template", "style", "noscript"}
            or "hidden" in node.attrib
            or "disabled" in node.attrib
            or node.get("aria-hidden", "").lower() == "true"
            or {"hidden", "visually-hidden", "d-none"}.intersection(node.get("class", "").split())
            or _HIDDEN.search(node.get("style", ""))
        ):
            node.drop_tree()
    return page


def _entry(section: str, title: str, raw: str, href: str) -> tuple[str, dict]:
    item = {
        "title": title,
        "sections": [section],
        "raw_stamp": raw,
        "stamp": "",
        "url": "",
        "filename": "",
        "aliases": [],
    }
    fallback = "review/" + _name(section + "/" + title)
    try:
        url = quote(urldefrag(urljoin(BASE, href.strip()))[0], safe=":/?&=%+;,@!$'()*[]")
        path = unquote(urlsplit(url).path)
        if not href.strip() or "\\" in path or not _allowed(url):
            raise ValueError
    except ValueError:
        return fallback, {**item, "error": "Отсутствует или не разрешена ссылка на прайс АДЛ"}
    item["url"] = url
    item["filename"] = storage.safe_name(path)
    ext = Path(path).suffix.lower()
    if ext == ".xlsx" and (match := _BOOK.fullmatch(path)):
        key = "xlsx/" + match[1].lower()
        fmt = "%d.%m.%Y %H:%M:%S"
    elif ext == ".pdf" and _name(section) == _SPECIAL:
        key = _campaign(title)
        fmt = "%d.%m.%Y"
    else:
        return fallback, {**item, "error": "Неизвестный формат или раздел прайса АДЛ"}
    if not title or not section:
        item["error"] = "Пропущено название или раздел прайса АДЛ"
    try:
        stamp = datetime.strptime(raw, fmt)
        if stamp.strftime(fmt) != raw:
            raise ValueError
        item["stamp"] = (
            stamp.date().isoformat() if ext == ".pdf" else stamp.isoformat(timespec="seconds")
        )
    except ValueError:
        item["error"] = "Отсутствует или изменилась дата либо точность публикации АДЛ"
    return key, item


def _latest(items: list[dict]) -> dict:
    latest = max(items, key=lambda it: (not it.get("error"), it["stamp"])).copy()
    latest["sections"] = list(dict.fromkeys(s for it in items for s in it["sections"]))
    latest["aliases"] = sorted({alias for it in items for alias in it.get("aliases", [])})
    if len({it["url"] for it in items if it["stamp"] == latest["stamp"]}) > 1:
        latest["error"] = "Одна дата соответствует нескольким разным файлам АДЛ"
    return latest


def discover(source: str) -> dict[str, dict]:
    """Один снимок HTML. Наличие ошибки одной строки не отменяет другие серии."""
    groups = defaultdict(list)
    for table in _visible(source).xpath("//table[.//tr/td]"):
        headings = table.xpath("preceding::h2[1]")
        if not headings:
            continue
        section = _clean(headings[0].text_content())
        for row in table.xpath("./tr[td]|./tbody/tr[td]"):
            cells = row.xpath("./td")
            if len(cells) < 3:
                continue
            title, raw = (_clean(c.text_content()) for c in cells[:2])
            for href in cells[2].xpath(".//a/@href"):
                key, item = _entry(section, title, raw, href)
                groups[key].append(item)
    if not groups:
        raise SourceFormatError("Не найдены ссылки на прайсы АДЛ", 200)
    return {key: _latest(items) for key, items in groups.items()}


def _stamp(item: dict) -> str:
    value = (item.get("stamp") or "").replace(" ", "T")
    if len(value) not in {10, 19}:
        return ""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return ""
    normal = parsed.date().isoformat() if len(value) == 10 else parsed.isoformat(timespec="seconds")
    return value if value == normal else ""


def action(item: dict, accepted: dict | None = None) -> str:
    """Сравнение с принятой датой той же серии, без сетевого запроса файла."""
    current = _stamp(item)
    if item.get("error") or not current:
        return "review"
    if not accepted:
        return "download"
    previous = _stamp(accepted)
    if len(current) != len(previous) or current < previous:
        return "review"
    return "download" if current > previous or accepted.get("missing_original") else "unchanged"


def _aliases(key: str, item: dict) -> set[str]:
    aliases = set(item.get("aliases", []))
    aliases.add(key)
    prefix = key.partition("/")[0]
    for field in ("title", "filename"):
        if value := _name(item.get(field) or ""):
            aliases.add(f"{prefix}:{field}:{value}")
    return aliases


def _matches(index: dict[str, set[str]], key: str, item: dict) -> set[str]:
    # Совпадение по двум признакам сильнее одного повторяющегося имени.
    # Расхождение признаков требует проверки, а не произвольного выбора.
    if known := index.get(key):
        return known
    prefix = key.partition("/")[0]
    title = index.get(f"{prefix}:title:{_name(item.get('title') or '')}", set())
    filename = index.get(f"{prefix}:filename:{_name(item.get('filename') or '')}", set())
    return (title & filename) or (title | filename)


def plan(found: dict[str, dict], accepted: dict[str, dict], force: str | None = None) -> list[dict]:
    """Сначала книги, затем спеццены. Новые алиасы сохраняются вместе с item."""
    index = defaultdict(set)
    for key, previous in accepted.items():
        for alias in _aliases(key, previous):
            index[alias].add(key)
    assigned = defaultdict(list)
    for discovered, item in found.items():
        aliases = _aliases(discovered, item)
        matches = _matches(index, discovered, item)
        if discovered in accepted:
            key = discovered
        elif len(matches) == 1:
            key = next(iter(matches))
        else:
            key = discovered
            if matches:
                item = {**item, "error": "Неоднозначное соответствие прежним сериям АДЛ"}
        if key in accepted:
            aliases.update(_aliases(key, accepted[key]))
        assigned[key].append({**item, "aliases": sorted(aliases)})

    result = []
    for key, items in assigned.items():
        item = items[0]
        if len(items) > 1:
            if len({(_name(it["title"]), _name(it["filename"])) for it in items}) == 1:
                item = _latest(items)
            else:
                item["error"] = "Одна принятая серия АДЛ соответствует нескольким публикациям"
        previous = accepted.get(key)
        decision = action(item, previous)
        if key == force and decision == "unchanged":
            decision = "download"
        reason = item.get("error", "")
        if decision == "review":
            reason = reason or "Дата или точность публикации АДЛ требует проверки"
            if before := (previous or {}).get("stamp"):
                shown = item.get("raw_stamp") or item.get("stamp") or "нет"
                reason += f" · на сайте {shown}, принята {before}"
        result.append(dict(key=key, item=item, action=decision, reason=reason))
    for key, item in accepted.items():
        if key not in assigned:
            result.append(
                dict(key=key, item=item, action="missing", reason="Ссылка на серию АДЛ исчезла")
            )
    return sorted(result, key=lambda step: not step["key"].startswith("xlsx/"))


class _Session(http.DownloadSession):
    """Дополнительная привязка всех переходов к HTTPS и доменам АДЛ."""

    def permitted(self, url: str) -> bool:
        if not _allowed(url):
            raise SourceAccessError("Разрешены только HTTPS-ссылки АДЛ")
        return super().permitted(url)


class AcceptedSeries(Protocol):
    async def accepted(self, source_id: UUID) -> dict[str, dict]: ...


class AdlClient:
    """Один экземпляр на групповую проверку. Каждый файл получает отдельный тайм-аут."""

    def __init__(self, http: http.SupplierHTTP, source: dict) -> None:
        self.http = http
        self.source = source
        self._robots = {}

    @contextmanager
    def _session(self) -> Iterator[_Session]:
        with httpx.Client(transport=http.PinnedTransport(), trust_env=False) as client:
            session = _Session(self.source, None, self.http.timeout, client, client)
            session.robots = self._robots
            yield session

    def listing(self) -> dict[str, dict]:
        with self._session() as session, session.response(self.source["url"]) as (response, _):
            http.require_ok(response)
            data = b"".join(session.chunks(response, min(self.http.max_bytes, 2_000_000)))
            try:
                return discover(data.decode("utf-8-sig"))
            except UnicodeDecodeError as error:
                raise SourceFormatError("Неверная кодировка страницы АДЛ", 200) from error

    async def probe(self, repository: AcceptedSeries) -> SourceConnectionResult:
        """Проверка страницы сверяет серии и даты без запросов оригиналов и приёмки."""
        try:
            found = await asyncio.to_thread(self.listing)
        except (SourceAccessError, SourceFormatError) as error:
            return SourceConnectionResult(False, error.http_status, str(error))
        accepted = await repository.accepted(self.source["id"])
        issues = [
            f"{step['item']['title']} · {step['reason']}"
            for step in plan(found, accepted)
            if step["action"] in {"missing", "review"}
        ]
        if issues:
            return SourceConnectionResult(False, 200, " / ".join(issues)[:1000])
        return SourceConnectionResult(True, 200)

    def validate(self, path: Path, item: dict) -> None:
        """Проверка временного файла перед штатной приёмкой загрузки."""
        if not 0 < path.stat().st_size <= self.http.max_bytes:
            raise SourceFormatError("Недопустимый размер файла АДЛ", 200)
        extension = Path(item["filename"]).suffix.lower().lstrip(".")
        if extension not in {"pdf", "xlsx"} or file_format(path) != extension:
            raise SourceFormatError("Содержимое файла не соответствует формату прайса АДЛ", 200)
        self.http.validate_file(path, extension, item["filename"])

    def download(self, item: dict, path: Path) -> str:
        """Один GET принятого решения. Результат появляется только после валидации."""
        with NamedTemporaryFile(dir=path.parent, delete=False) as staging:
            temporary = Path(staging.name)
        try:
            with self._session() as session, session.response(item["url"]) as (response, _):
                http.require_ok(response)
                mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                if mime in {"text/html", "application/xhtml+xml"}:
                    raise SourceFormatError("Вместо прайса АДЛ получена HTML-страница", 200)
                with temporary.open("wb") as stream:
                    for part in session.chunks(response, self.http.max_bytes):
                        stream.write(part)
            self.validate(temporary, item)
            sha = storage.digest(temporary)
            temporary.replace(path)
            return sha
        finally:
            temporary.unlink(missing_ok=True)
