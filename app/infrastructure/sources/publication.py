# app/infrastructure/sources/publication.py
"""Поиск публикаций по назначению ссылки, тексту её блока и дате версии."""

import re
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath
from urllib.parse import (
    parse_qsl,
    quote,
    unquote,
    urldefrag,
    urlencode,
    urljoin,
    urlsplit,
    urlunsplit,
)

from app.application.source_ports import SourceFormatError
from app.application.supplier_enrichment import supplier_url
from app.infrastructure.sources.http_auth import document
from app.infrastructure.sources.santech.rules import dates, key

FORMATS = {"xlsx", "xls", "csv", "pdf"}
_PRICE = re.compile(r"прайс|прейскурант|ценник|price(?:s|list)?\b|список цен", re.I)
_DOWNLOAD = re.compile(r"скачать|загрузить прайс|download|выгрузить", re.I)
_SECTION = re.compile(r"документ|каталоги|catalogs|documents|загрузки|downloads", re.I)
_OTHER = re.compile(
    r"сертификат|инструкци|презентаци|бланк заказа|образец|certificate|conditions|manual", re.I
)
_CONTROLS = "//a | //button | //*[@role='button' or @data-href or @data-download-url] | //input[@type='button' or @type='submit']"
_HIDDEN = re.compile(r"(?:^|\s)(?:visually-hidden|d-none|ss-d-none|hidden)(?:\s|$)")


class PriceLinkMissing(SourceFormatError):
    """На странице нет подходящего файла."""


@dataclass(frozen=True, slots=True)
class Candidate:
    url: str
    day: date | None
    priority: tuple[int, int]
    action: str = ""
    extension: str = ""
    local_file: Path | None = None
    filename: str = ""


@dataclass(slots=True)
class Listing:
    files: list[Candidate]
    pages: list[str]


def local_text(node) -> str:
    """Останавливается до контейнера нескольких независимых ссылок."""
    parts = []
    for parent in list(node.iterancestors())[:4]:
        if parent.tag in {"body", "html", "nav", "footer", "header"}:
            break
        if len(parent.xpath(".//a | .//button | .//*[@role='button']")) > 1:
            break
        text = " ".join(parent.text_content().split())
        if len(text) > 500:
            break
        parts = [text, *parent.xpath(".//time/@datetime")]
        if _PRICE.search(text) and dates(" ".join(parts)):
            break
    return " ".join(parts)


def get_action(node, base: str) -> str:
    forms = node.xpath("ancestor::form[1]")
    if (
        not forms
        or node.tag not in {"button", "input"}
        or node.get("type", "submit").lower() != "submit"
    ):
        return ""
    form = forms[0]
    if form.get("method", "get").lower() != "get" or form.xpath(".//input[@type='password']"):
        return ""
    parts = urlsplit(urljoin(base, form.get("action") or base))
    values = [
        (n.get("name"), n.get("value", ""))
        for n in form.xpath(".//input[@name and @type='hidden' and not(@disabled)]")
    ]
    if node.get("name"):
        values.append((node.get("name"), node.get("value", "")))
    if len(values) > 32:
        return ""
    return urlunsplit(parts._replace(query=urlencode(parse_qsl(parts.query) + values), fragment=""))


def listing(
    page,
    base: str,
    rule: str = "",
    *,
    strict_xlsx: bool = False,
    actions=False,
    hosts: set[str] | None = None,
) -> Listing:
    files = []
    pages = {}
    for node in page.xpath(_CONTROLS)[:1800]:
        raw = next(
            (
                node.get(attr)
                for attr in ("data-download-url", "data-url", "data-href", "href")
                if node.get(attr)
                and not node.get(attr).lower().startswith(("#", "javascript:", "blob:"))
            ),
            "",
        )
        try:
            raw = raw or get_action(node, base)
            address = supplier_url(urldefrag(urljoin(base, raw))[0]) if raw else None
        except ValueError:
            continue
        action = node.get("data-ppc-action", "") if actions and not raw else ""
        if not action and (not address or address == base):
            continue
        if address and hosts is not None and urlsplit(address).hostname not in hosts:
            continue
        name = " ".join(
            filter(
                None,
                (
                    node.text_content(),
                    node.get("title"),
                    node.get("aria-label"),
                    node.get("value"),
                    " ".join(node.xpath(".//img/@alt")),
                ),
            )
        )
        near = local_text(node)
        label = f"{name} {near}"
        path = unquote(urlsplit(address or "").path)
        names = (
            [
                value
                for _, value in parse_qsl(urlsplit(address or "").query, max_num_fields=128)
                if PurePosixPath(value).suffix.lower().lstrip(".") in FORMATS
            ]
            if (address or "").count("&") < 128
            else []
        )
        filename = node.get("download") or next(iter(names), path)
        ext = PurePosixPath(filename).suffix.lower().lstrip(".")
        basename = path.rsplit("/", 1)[-1]
        price = bool(_PRICE.search(label) or _PRICE.search(basename))
        matches = bool(rule and key(rule) in key(label))
        if _OTHER.search(basename) or (_OTHER.search(label) and not _PRICE.search(name)):
            continue
        if strict_xlsx and ext != "xlsx":
            continue
        advertised = ext in FORMATS
        attachment = (
            advertised
            or node.get("download") is not None
            or (
                ext in {"", "php", "aspx", "ashx", "asp"}
                and (_DOWNLOAD.search(name) or _DOWNLOAD.search(basename) or action)
            )
        )
        if (
            address
            and not attachment
            and (_PRICE.search(name + " " + basename) or _SECTION.search(name))
        ):
            pages[address] = max(
                pages.get(address, 0), 2 if _PRICE.search(name + " " + basename) else 1
            )
        if rule and not matches:
            continue
        if not attachment and not (matches and not ext):
            continue
        if not price and not matches and ext not in {"xlsx", "xls", "csv"}:
            continue
        in_overlay = any(
            p.tag in {"nav", "footer", "header", "dialog"}
            or p.get("hidden") is not None
            or p.get("aria-hidden") == "true"
            or _HIDDEN.search(p.get("class", ""))
            for p in node.iterancestors()
        )
        published = dates(near) or dates(name) or dates(filename)
        files.append(
            Candidate(
                address or "",
                max(published, default=None),
                (int(matches or price), int(not in_overlay)),
                action,
                ext,
            )
        )
    return Listing(files, sorted(pages, key=pages.get, reverse=True))


def latest(files: list[Candidate], modified=None) -> Candidate:
    if not files:
        raise PriceLinkMissing("Ссылка на прайс не найдена", 200)
    priority = max(item.priority[0] for item in files)
    versions = {}
    for item in files:
        if item.priority[0] != priority:
            continue
        identity = quote(item.url, safe=":/?&=%+;,@!$'()*[]"), item.action
        other = versions.get(identity)
        if other is not None:
            best = max((other, item), key=lambda i: i.priority)
            item = replace(best, day=max((d for d in (other.day, item.day) if d), default=None))
        versions[identity] = item
    ranked = list(versions.values())
    if (
        modified
        and len(ranked) <= 8
        and any(i.day for i in ranked)
        and any(not i.day for i in ranked)
    ):
        ranked = [
            replace(i, day=datetime.fromtimestamp(stamp, UTC).date())
            if not i.day and i.url and (stamp := modified(i.url)) is not None
            else i
            for i in ranked
        ]
    newest = max(item.day or date.min for item in ranked)
    recent = [item for item in ranked if (item.day or date.min) == newest]
    visibility = max(item.priority[1] for item in recent)
    choices = {(item.url, item.action): item for item in recent if item.priority[1] == visibility}
    if len(choices) > 1 and modified and len(choices) <= 8 and all(i.url for i in choices.values()):
        times = [(modified(item.url), item) for item in choices.values()]
        if all(stamp is not None for stamp, _ in times):
            last = max(stamp for stamp, _ in times)
            choices = {(i.url, i.action): i for stamp, i in times if stamp == last}
    if len(choices) > 1:
        raise SourceFormatError(
            "Найдены разные прайсы одной актуальности. Уточните текст ссылки в профиле источника",
            200,
        )
    return next(iter(choices.values()))


def find_link(body: bytes, url: str, text_rule: str, *, require_xlsx_suffix: bool = False) -> str:
    return latest(
        listing(document(body), url, text_rule, strict_xlsx=require_xlsx_suffix).files
    ).url
