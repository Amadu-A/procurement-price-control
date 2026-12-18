# app/infrastructure/specification_web.py
"""Изолированное чтение прямых карточек продавцов без учётных данных."""

import asyncio
import json
import logging
import re
import time
from collections import defaultdict
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import httpx

from app.application.source_ports import SourceAccessError
from app.application.supplier_enrichment import supplier_url
from app.domain.catalog import fingerprint
from app.domain.specification_online import document_link, now
from app.infrastructure.seller_pages import parse, reparse_cached
from app.infrastructure.sources.http import DownloadSession, PinnedTransport, require_ok


def omit_query(record):
    return not isinstance(record.args, tuple) or not any(
        isinstance(v, httpx.URL) and v.query for v in record.args
    )


logging.getLogger("httpx").addFilter(omit_query)


_PRIVATE = re.compile(
    r"(?:^|[/\s?&#;=])(?:access[_-]?token|auth(?:orization)?|bearer|(?:x-)?api[_-]?key|"
    r"password|passwd|secret|signature|token|key|session(?:id)?|jwt|sig|credential|x-amz-[a-z-]+)(?=[=\s/:])|"
    r"(?:https?:)?//[^/?#]*@|(?:^|[/?=&\s])sk-[a-z0-9_-]{16,}",
    re.I,
)


def public_link(url: str) -> str:
    """Сохраняем вариант товара в пути и query, удаляем только метки отслеживания.

    Перед соединением PinnedTransport дополнительно проверяет все DNS-ответы.
    """
    error = "Неподходящий адрес результата"
    if not isinstance(url, str) or len(url) > 3000 or "\x7f" in url:
        raise SourceAccessError(error)
    decoded = url
    for _ in range(4):
        if _PRIVATE.search(decoded) or any(ord(c) < 32 or c == "\\" for c in decoded):
            raise SourceAccessError(error)
        normalized = unquote(decoded)
        if normalized == decoded:
            break
        decoded = normalized
    else:
        raise SourceAccessError(error)
    url = url.partition("#")[0]
    if not supplier_url(url):
        raise SourceAccessError(error)
    parts = urlsplit(url)
    try:
        # Используем тот же IDNA, что и при реальном сетевом запросе.
        host = httpx.URL(url).raw_host.decode("ascii").lower().rstrip(".")
    except (UnicodeError, ValueError, httpx.InvalidURL):
        raise SourceAccessError(error) from None
    if (
        "." not in host
        or len(host) > 253
        or host.endswith(
            (
                ".localhost",
                ".local",
                ".internal",
                ".lan",
                ".home",
                ".localdomain",
                ".onion",
                ".arpa",
            )
        )
        or host.startswith(("metadata.", "metadata-", "instance-data."))
        or re.fullmatch(r"(?:0x[a-f\d]+|\d+)(?:\.(?:0x[a-f\d]+|\d+))*", host)
        or any(
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in host.split(".")
        )
    ):
        raise SourceAccessError(error)
    query = "&".join(
        x
        for x in parts.query.split("&")
        if x
        and not unquote(x)
        .lower()
        .startswith(
            ("srsltid=", "utm_", "gclid=", "yclid=", "fbclid=", "msclkid=", "ysclid=", "_openstat=")
        )
    )
    return parts._replace(netloc=host, query=query).geturl()


def retry_after(value):
    if not value:
        return 60
    if value.isdigit() and len(value) <= 9:
        return max(1, int(value))
    try:
        return max(1, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return 60


class Limited(SourceAccessError):
    def __init__(self, header):
        self.delay = retry_after(header)
        super().__init__("Ограничение частоты. HTTP 429", 429)


def guarded_request(request):
    for key in ("cookie", "authorization", "proxy-authorization", "x-api-key"):
        request.headers.pop(key, None)
    _card_url(str(request.url))


def _card_url(url):
    link = public_link(url)
    if document_link(link):
        raise SourceAccessError("Документ вместо карточки товара")
    return link


def rate_limit(response):
    if response.status_code in {429, 503} and (
        response.status_code == 429 or "retry-after" in response.headers
    ):
        raise Limited(response.headers.get("retry-after"))


def load_page(url, settings, allow_render=False):
    url = _card_url(url)
    host = urlsplit(url).hostname
    domains = {host, "www." + host.removeprefix("www."), host.removeprefix("www.")}
    timeout = settings.spec_web_timeout
    limit = settings.spec_web_max_bytes
    with httpx.Client(
        transport=PinnedTransport(),
        trust_env=False,
        timeout=timeout,
        event_hooks={"request": [guarded_request], "response": [rate_limit]},
    ) as client:
        session = DownloadSession(
            dict(url=url, config={"allowed_hosts": list(domains)}), None, timeout, client, client
        )
        with session.response(url) as (r, final):
            require_ok(r)
            final = _card_url(final)
            if r.headers.get("content-type", "").split(";")[0].strip().lower() not in (
                "text/html",
                "application/xhtml+xml",
            ):
                raise SourceAccessError("Ответ не является HTML")
            raw = b"".join(session.chunks(r, limit))
            header = raw[:1024].lstrip(b"\xef\xbb\xbf\0 \t\r\n")
            if b"%PDF-" in header.upper() or header.startswith(
                (b"PK\x03\x04", b"\xd0\xcf\x11\xe0", b"{\\rtf")
            ):
                raise SourceAccessError("Документ вместо карточки товара")
            charset = r.charset_encoding or (
                "cp1251" if b"windows-1251" in raw[:2048].lower() else "utf-8"
            )
            body = raw.decode(
                charset if charset.lower() in ("windows-1251", "cp1251", "utf-8") else "utf-8",
                "replace",
            )
        if re.search(
            r"<title[^>]*>[^<]{0,80}(?:captcha|доступ ограничен|just a moment|проверка браузера|access denied|проверка безопасности)",
            body,
            re.I,
        ):
            raise SourceAccessError("Требуется проверка сайта")
        return dict(body=body, final=final)


class OnlineClient:
    def __init__(self, s, storage):
        self.s = s
        self.cache = storage.path("public_search_cache")
        self.page_limit = asyncio.Semaphore(s.spec_web_pages)
        self.domains = defaultdict(lambda: asyncio.Semaphore(s.spec_web_per_domain))
        self.locks = defaultdict(asyncio.Lock)
        self.until = defaultdict(float)
        self.last_cleanup = 0

    def path(self, group, *keys):
        return self.cache / (group + "-" + fingerprint(["kimi-card-v2", *keys]) + ".json")

    def get(self, path):
        try:
            entry = json.loads(path.read_text("utf8"))
            if entry["expires"] > time.time():
                return entry["value"]
        except (ValueError, KeyError, OSError):
            pass
        return None

    def put(self, path, value, hours):
        path.parent.mkdir(exist_ok=True, parents=True)
        tmp = path.with_name(uuid4().hex + ".part")
        tmp.write_text(
            json.dumps(
                dict(expires=time.time() + hours * 3600, value=value),
                ensure_ascii=False,
                allow_nan=False,
            ),
            "utf8",
        )
        tmp.replace(path)

    def expire(self):
        if self.last_cleanup + 3600 > time.time():
            return
        self.last_cleanup = time.time()
        for path in self.cache.glob("*.json"):
            if self.get(path) is None:
                path.unlink(missing_ok=True)

    async def page(self, link, region, metrics, *, fresh=False, allow_render=False):
        url = _card_url(link)
        key = self.path("page", "v4", region, url)
        async with self.locks[key]:
            if not fresh and (cached := self.get(key)):
                _card_url(cached["url"])
                metrics["page_hits"] += 1
                return reparse_cached(cached)
            host = urlsplit(url).hostname.removeprefix("www.")
            async with self.domains[host], self.page_limit:
                if self.until[host] > time.monotonic():
                    raise SourceAccessError("Сайт ограничил частоту")
                metrics["sites"] += 1
                try:
                    data = await asyncio.to_thread(load_page, url, self.s, False)
                except Limited as e:
                    self.until[host] = time.monotonic() + e.delay
                    raise
                result = await asyncio.to_thread(parse, data["body"], data["final"], now())
                # Кешируем материалы, включая противоречивые. Решения по потребностям независимы.
                # Ошибки загрузки сюда не попадают.
                self.put(key, result, self.s.spec_web_price_hours)
                return result
