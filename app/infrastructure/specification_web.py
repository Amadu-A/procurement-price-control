# app/infrastructure/specification_web.py
"""Раздельные клиенты внутреннего поиска и изолированной загрузки публичных страниц."""

import asyncio
import json
import logging
import re
import time
from collections import defaultdict
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from hashlib import sha256
from urllib.parse import urldefrag, urlsplit
from uuid import uuid4

import httpx
from lxml import html

from app.application.source_ports import SourceAccessError
from app.application.supplier_enrichment import supplier_url
from app.domain.catalog import fingerprint
from app.domain.specification_online import now
from app.infrastructure.seller_pages import parse
from app.infrastructure.sources.browser import BrowserPublication
from app.infrastructure.sources.http import DownloadSession, PinnedTransport, require_ok


def omit_query(record):
    return not isinstance(record.args, tuple) or not any(
        isinstance(v, httpx.URL) and v.query for v in record.args
    )


logging.getLogger("httpx").addFilter(omit_query)


def public_link(url, engine=""):
    value = urldefrag(str(url or ""))[0]
    parts = urlsplit(value)
    if parts.query:
        query = "&".join(
            x
            for x in parts.query.split("&")
            if not x.lower().startswith(("srsltid=", "utm_", "gclid=", "yclid="))
        )
        value = parts._replace(query=query).geturl()
    if (
        engine == "brave"
        and not parts.netloc
        and re.fullmatch(r"/go/v1/[a-zA-Z0-9_-]+", parts.path)
    ):
        value = "https://search.brave.com" + parts.path
    if (
        len(value) > 3000
        or not supplier_url(value)
        or re.search(
            r"(?i)[?&](?:access_token|token|key|auth|signature|session|password|secret|api_key)=",
            value,
        )
    ):
        raise SourceAccessError("Неподходящий адрес результата")
    return value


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
    request.headers.pop("cookie", None)
    public_link(str(request.url))


def rate_limit(response):
    if response.status_code in {429, 503} and (
        response.status_code == 429 or "retry-after" in response.headers
    ):
        raise Limited(response.headers.get("retry-after"))


def render(session, grid, url, body, limit):
    """Только уже проверенный документ и небольшие одноимённые ресурсы без состояния входа."""
    with BrowserPublication(grid).browser(session.time_left()) as browser:
        context = browser.new_context(service_workers="block", accept_downloads=False)
        try:
            page = context.new_page()
            context.route_web_socket("**/*", lambda ws: ws.close())
            left, requests = limit, 0
            policy = "default-src 'none'; script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-src 'none'; worker-src 'none'; base-uri 'none'; form-action 'none'"

            def route(item):
                nonlocal left, requests
                req = item.request
                requests += 1
                if req.method != "GET" or requests > 12 or req.frame != page.main_frame:
                    return item.abort()
                if requests == 1 and req.url == url:
                    return item.fulfill(
                        body=body,
                        content_type="text/html; charset=utf-8",
                        headers={"Content-Security-Policy": policy},
                    )
                if (
                    req.resource_type not in {"script", "fetch", "xhr"}
                    or urlsplit(req.url).netloc != urlsplit(url).netloc
                    or left <= 0
                ):
                    return item.abort()
                try:
                    with session.response(req.url) as (r, _):
                        require_ok(r)
                        mime = r.headers.get("content-type", "").split(";")[0]
                        if mime not in {
                            "application/javascript",
                            "text/javascript",
                            "application/json",
                        }:
                            return item.abort()
                        payload = b"".join(session.chunks(r, left))
                        left -= len(payload)
                        return item.fulfill(body=payload, content_type=mime)
                except Exception:
                    left = 0
                    return item.abort()

            context.route("**/*", route)
            page.goto(url, wait_until="domcontentloaded", timeout=session.time_left() * 1000)
            page.locator("h1").first.wait_for(timeout=min(3500, 1000 * session.time_left()))
            return page.content()[:limit]
        finally:
            context.close()


def load_page(url, settings, allow_render):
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
            if r.headers.get("content-type", "").split(";")[0].lower() not in (
                "text/html",
                "application/xhtml+xml",
            ):
                raise SourceAccessError("Ответ не является HTML")
            raw = b"".join(session.chunks(r, limit))
            charset = r.charset_encoding or (
                "cp1251" if b"windows-1251" in raw[:2048].lower() else "utf-8"
            )
            body = raw.decode(
                charset if charset.lower() in ("windows-1251", "cp1251", "utf-8") else "utf-8",
                "replace",
            )
        if host == "search.brave.com" and urlsplit(url).path.startswith("/go/v1/"):
            targets = {
                a
                for a in html.fromstring(body).xpath("//a/@href")
                if a.startswith(("https://", "http://"))
            }
            if len(targets) != 1:
                raise SourceAccessError("Неоднозначная ссылка поисковика")
            return dict(target=public_link(targets.pop()))
        if re.search(
            r"<title[^>]*>[^<]{0,80}(?:captcha|доступ ограничен|just a moment|проверка браузера|access denied|проверка безопасности)",
            body,
            re.I,
        ):
            raise SourceAccessError("Требуется проверка сайта")
        rendered = False
        if (
            allow_render
            and not re.search(r"<h1\b|schema.org/Product|application/ld\+json", body, re.I)
            and re.search(r"""id=["'](?:app|root|__nuxt|__next)["']""", body, re.I)
            and not re.search("captcha|challenge-form", body, re.I)
        ):
            body = render(session, settings.supplier_browser_url, final, body, limit)
            rendered = True
        return dict(
            body=body, final=final, rendered=rendered, digest=sha256(body.encode()).hexdigest()
        )


class OnlineClient:
    def __init__(self, s, storage):
        self.s = s
        self.cache = storage.path("public_search_cache")
        self.search_limit = asyncio.Semaphore(s.spec_web_concurrency)
        self.page_limit = asyncio.Semaphore(s.spec_web_pages)
        self.domains = defaultdict(lambda: asyncio.Semaphore(s.spec_web_per_domain))
        self.locks = defaultdict(asyncio.Lock)
        self.gate = asyncio.Lock()
        self.until = defaultdict(float)
        self.last = 0
        self.last_cleanup = 0

    def path(self, group, *keys):
        return self.cache / (
            group + "-" + fingerprint(["v1" if group == "search" else "v2", *keys]) + ".json"
        )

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
        tmp = path.with_suffix("." + str(uuid4()) + ".part")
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

    async def search(self, query, region, metrics):
        params = dict(q=query, format="json", language="ru", categories="general", pageno=1)
        s = self.s
        path = self.path("search", s.spec_web_url, region, params, s.spec_web_results)
        async with self.locks[path]:
            if cached := self.get(path):
                metrics["search_hits"] += 1
                return dict(cached, cached=True)
            async with self.search_limit:
                async with self.gate:
                    await asyncio.sleep(max(0, self.last + s.spec_web_interval - time.monotonic()))
                    if self.until["search"] > time.monotonic():
                        raise SourceAccessError("SearXNG ограничил частоту")
                    self.last = time.monotonic()
                metrics["searches"] += 1
                async with (
                    asyncio.timeout(s.spec_web_timeout),
                    httpx.AsyncClient(trust_env=False, timeout=s.spec_web_timeout) as client,
                ):
                    async with client.stream("GET", s.spec_web_url, params=params) as r:
                        if r.status_code in (429, 503):
                            self.until["search"] = time.monotonic() + retry_after(
                                r.headers.get("retry-after")
                            )
                        r.raise_for_status()
                        data = bytearray()
                        async for part in r.aiter_bytes(65536):
                            data.extend(part)
                            if len(data) > s.spec_web_max_bytes:
                                raise SourceAccessError("Слишком большая поисковая выдача")
                result = json.loads(data)
                hits = []
                for x in result["results"][: s.spec_web_results]:
                    try:
                        url = public_link(x["url"], x.get("engine", ""))
                    except (ValueError, KeyError, SourceAccessError):
                        continue
                    hits.append(
                        dict(url=url, title=str(x.get("title", ""))[:300], engine=x.get("engine"))
                    )
                errors = result.get("unresponsive_engines", [])
                output = dict(query=query, results=hits, errors=errors, http=200, checked_at=now())
                if hits or not errors and not result["results"]:
                    self.put(
                        path, output, s.spec_web_search_hours if hits else s.spec_web_empty_hours
                    )
                return output

    async def page(self, link, region, metrics, *, fresh=False, allow_render=True):
        url = public_link(link)
        key = self.path("page", region, url)
        async with self.locks[key]:
            if not fresh and (cached := self.get(key)):
                metrics["page_hits"] += 1
                return cached
            host = urlsplit(url).hostname.removeprefix("www.")
            async with self.domains[host], self.page_limit:
                if self.until[host] > time.monotonic():
                    raise SourceAccessError("Сайт ограничил частоту")
                metrics["links" if host == "search.brave.com" else "sites"] += 1
                try:
                    data = await asyncio.to_thread(
                        load_page, url, self.s, allow_render and self.s.spec_web_render
                    )
                except Limited as e:
                    self.until[host] = time.monotonic() + e.delay
                    raise
                if "target" in data:
                    self.put(key, data, self.s.spec_web_search_hours)
                    return data
                if data["rendered"]:
                    metrics["renders"] += 1
                fact_key = self.path("facts", region, data["final"], data["digest"])
                if fact := self.get(fact_key):
                    metrics["facts_hits"] += 1
                    result = dict(fact, checked_at=now())
                else:
                    result = await asyncio.to_thread(parse, data.pop("body"), data["final"], now())
                    result.update(digest=data["digest"], rendered=data["rendered"])
                    if not result["conflicts"]:
                        self.put(fact_key, result, self.s.spec_web_facts_days * 24)
                if result["name"] and not result["conflicts"]:
                    self.put(key, result, self.s.spec_web_price_hours)
                return result
