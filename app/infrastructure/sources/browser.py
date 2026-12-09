# app/infrastructure/sources/browser.py
"""Чтение динамической публикации в Chromium через Selenium Grid и Playwright."""

import re
from base64 import b64decode
from contextlib import contextmanager, suppress
from pathlib import Path
from time import monotonic
from urllib.parse import unquote, urljoin, urlsplit
from uuid import uuid4

import httpx
from playwright.sync_api import Error as BrowserError
from playwright.sync_api import sync_playwright

from app.application.source_ports import BrowserUnavailable, SourceAccessError, SourceFormatError
from app.application.supplier_enrichment import supplier_origin
from app.infrastructure.sources.http_auth import document
from app.infrastructure.sources.publication import FORMATS, Candidate, Listing, latest, listing

_SELECTOR = "a, button, [role=button], input[type=button], input[type=submit]"
_FLAGS = [
    "--headless=new",
    "--disable-dev-shm-usage",
    "--disable-background-networking",
    "--proxy-server=http://127.0.0.1:9",
    "--proxy-bypass-list=<-loopback>",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
]
_CSP = "object-src 'none'; frame-src 'none'; worker-src 'none'; form-action 'none'; base-uri 'self'"


def browser_response_headers(upstream) -> dict[str, str]:
    """Передаёт Chromium тип содержимого и политики сервера для этого ресурса."""
    names = (
        "content-type",
        "content-security-policy",
        "content-security-policy-report-only",
        "x-frame-options",
        "permissions-policy",
        "referrer-policy",
        "cross-origin-opener-policy",
        "cross-origin-resource-policy",
        "cross-origin-embedder-policy",
        "access-control-allow-origin",
        "access-control-allow-credentials",
        "x-content-type-options",
    )
    headers = {name: upstream.headers[name] for name in names if name in upstream.headers}
    headers.setdefault("content-type", "application/octet-stream")
    return headers


class CabinetNetwork:
    """Передаёт только разрешённые запросы вкладки через проверенный HTTP-транспорт."""

    def __init__(self, session, assets, captcha_sessions, login_url: str, publication: str) -> None:
        self.session = session
        self.assets = assets
        self.captcha_sessions = captcha_sessions
        self.login_url = login_url
        self.publication = publication
        self.stage = "Открытие главной страницы"
        self.login_active = False
        self.authenticated = False
        self.error: SourceAccessError | None = None
        self.remaining = 12_000_000
        self.requests = 0

    def timeout(self) -> int:
        return max(1, int(self.session.time_left() * 1000))

    def check(self) -> None:
        if self.error:
            raise self.error

    def request_body(self, request) -> bytes | None:
        self.requests += 1
        if self.requests > 80 or self.remaining <= 0:
            raise SourceAccessError("Превышен лимит ресурсов кабинета")
        prior = request.redirected_from
        redirects = 0
        while prior:
            redirects += 1
            prior = prior.redirected_from
        if redirects > 5:
            raise SourceAccessError("Превышен лимит перенаправлений кабинета")
        body = request.post_data_buffer if request.method == "POST" else None
        if body is not None and len(body) > 65536:
            raise SourceAccessError("Превышен лимит тела запроса кабинета")
        return body

    def read_body(self, upstream) -> bytes:
        body = b"".join(self.session.chunks(upstream, min(4_000_000, self.remaining)))
        self.remaining -= len(body)
        return body

    def route_captcha(self, route, frame, main_frame) -> None:
        """Изолирует загрузчик страницы, прямой iframe и его собственные запросы."""
        request = route.request
        adapter = self.session.adapter
        kind = request.resource_type
        if self.authenticated or supplier_origin(main_frame.url) != self.session.origin:
            return route.abort()
        loader = frame == main_frame
        if loader:
            if (
                kind != "script"
                or request.method != "GET"
                or not adapter.captcha_loader(request.url)
            ):
                return route.abort()
        elif frame.parent_frame != main_frame:
            return route.abort()
        elif kind == "document":
            if request.method != "GET" or not adapter.captcha_url(request.url):
                return route.abort()
            if not adapter.captcha_document(request.url):
                raise SourceAccessError("Адрес документа iframe SmartCaptcha не разрешён")
        elif not adapter.captcha_document(frame.url):
            return route.abort()
        if (
            not adapter.captcha_url(request.url)
            or (
                not loader
                and kind != "document"
                and supplier_origin(request.url) != supplier_origin(frame.url)
            )
            or kind not in {"document", "script", "stylesheet", "image", "font", "xhr", "fetch"}
            or request.method not in {"GET", "POST"}
            or (request.method == "POST" and kind not in {"xhr", "fetch"})
        ):
            raise SourceAccessError("Ресурс iframe SmartCaptcha вне разрешённой области")
        payload = self.request_body(request)
        headers = {
            k: v for k, v in request.headers.items() if k.lower() in {"accept", "content-type"}
        }
        if any(
            adapter.contains_credentials(value, self.session.credentials)
            for value in [
                request.url,
                (payload or b"").decode("utf-8", "replace"),
                *headers.values(),
            ]
        ):
            raise SourceAccessError("Реквизиты кабинета запрещено передавать виджету")
        host = urlsplit(request.url).hostname
        expected_referrer = self.login_url if loader or kind == "document" else f"https://{host}/"
        referrer = request.headers.get("referer")
        # Сохраняем политику referrer браузера, передавая не больше исходного origin.
        if referrer and supplier_origin(referrer) == supplier_origin(expected_referrer):
            headers["referer"] = expected_referrer
        if request.headers.get("origin") in {expected_referrer.rstrip("/"), "null"}:
            headers["origin"] = request.headers["origin"]
        with self.captcha_sessions[host].response(
            request.url,
            browser_method=request.method,
            body=payload,
            browser_headers=headers,
            embedded=True,
        ) as (upstream, _):
            return self.fulfill_captcha(route, upstream)

    def fulfill_captcha(self, route, upstream) -> None:
        """Сохраняет ограничения ответа поставщика и изолирует документ виджета."""
        kind = route.request.resource_type
        status = upstream.status_code
        if 300 <= status < 400:
            raise SourceAccessError("Перенаправление ресурса SmartCaptcha остановлено", status)
        if status >= 400:
            raise SourceAccessError(
                f"SmartCaptcha вернула HTTP {status} · тип ресурса {kind}", status
            )
        mime = upstream.headers.get("content-type", "").partition(";")[0].strip().lower()
        if kind == "document" and mime not in {"text/html", "application/xhtml+xml"}:
            raise SourceAccessError("Узел SmartCaptcha не вернул HTML виджета", status)
        if kind == "script" and not mime.endswith(("javascript", "ecmascript")):
            raise SourceAccessError("Узел SmartCaptcha не вернул JavaScript виджета", status)
        headers = browser_response_headers(upstream)
        if kind == "document":
            policy = _CSP + "; sandbox allow-scripts allow-same-origin; connect-src 'self'"
            original = headers.get("content-security-policy")
            headers["content-security-policy"] = policy + (", " + original if original else "")
        if cookies := upstream.headers.get_list("set-cookie"):
            headers["Set-Cookie"] = "\n".join(cookies)
        return route.fulfill(status=status, headers=headers, body=self.read_body(upstream))

    def route(self, route, main_frame) -> None:
        request = route.request
        if self.error:
            return route.abort()
        try:
            frame = request.frame
        except BrowserError:
            # Без известного инициатора запрос не получает сессию поставщика.
            return route.abort()
        if frame != main_frame or self.session.adapter.captcha_url(request.url):
            try:
                return self.route_captcha(route, frame, main_frame)
            except (SourceAccessError, SourceFormatError) as exc:
                self.error = SourceAccessError(
                    self.stage + " · Загрузка SmartCaptcha · " + str(exc), exc.http_status
                )
                return route.abort()
        dest = request.url
        kind = request.resource_type
        method = request.method
        asset = (
            method == "GET"
            and kind in {"script", "stylesheet"}
            and self.session.adapter.asset_url(dest)
            and urlsplit(dest).path != "/robots.txt"
        )
        if not self.authenticated and self.session.adapter.vi_cabinet(dest):
            if kind == "document" and not self.error:
                self.error = SourceAccessError("Переход к прайсу до подтверждения входа остановлен")
            return route.abort()
        if (
            (not asset and supplier_origin(dest) != self.session.origin)
            or method not in {"GET", "POST"}
            or kind not in {"document", "script", "xhr", "fetch", "stylesheet"}
            or (
                method == "POST"
                and (not self.login_active or not self.session.adapter.safe_post(dest))
            )
        ):
            return route.abort()
        if any(
            secret and secret in unquote(dest if asset else urlsplit(dest).query)
            for secret in (self.session.credentials.password, self.session.credentials.username)
        ):
            return route.abort()
        try:
            payload = self.request_body(request)
            response = (
                self.assets.response(dest)
                if asset
                else self.session.response(
                    dest,
                    browser_method=method,
                    body=payload,
                    browser_headers=request.headers,
                    form_url=self.login_url,
                )
            )
            with response as (upstream, response_url):
                status = upstream.status_code
                if status in {301, 302, 303, 307, 308}:
                    target = urljoin(dest, upstream.headers.get("location", ""))
                    if (
                        not upstream.headers.get("location")
                        or supplier_origin(target) != self.session.origin
                    ):
                        raise SourceAccessError(
                            "Перенаправление входа на посторонний хост запрещено", status
                        )
                    if not self.authenticated and self.session.adapter.vi_cabinet(target):
                        raise SourceAccessError(
                            "Переход к прайсу до подтверждения входа остановлен", status
                        )
                    return route.fulfill(status=status, headers={"Location": target}, body=b"")
                if status in (401, 403, 429) or (kind == "document" and status >= 400):
                    raise self.session.adapter.http_failure(status, method, response_url, kind)
                body = self.read_body(upstream)
                headers = browser_response_headers(upstream)
                if asset:
                    return route.fulfill(status=status, headers=headers, body=body)
                if kind == "document":
                    embed = (
                        "'none'"
                        if self.authenticated
                        else self.session.adapter.CAPTCHA_FRAME_SOURCES
                    )
                    policy = f"object-src 'none'; frame-src {embed}; worker-src 'none'; form-action 'self'; base-uri 'self'"
                    upstream_policy = headers.get("content-security-policy")
                    headers["content-security-policy"] = policy + (
                        ", " + upstream_policy if upstream_policy else ""
                    )
                if cookies := upstream.headers.get_list("set-cookie"):
                    headers["Set-Cookie"] = "\n".join(cookies)
                return route.fulfill(status=status, headers=headers, body=body)
        except (SourceAccessError, SourceFormatError) as exc:
            self.error = SourceAccessError(self.stage + " · " + str(exc), exc.http_status)
        return route.abort()


class BrowserPublication:
    def __init__(self, grid: str):
        self.grid = grid.rstrip("/")

    @classmethod
    def dynamic_listing(cls, page) -> bool:
        for node in page.xpath("//button | //*[@role='button' or @onclick]"):
            label = (node.get("aria-label", "") + node.text_content()).lower()
            if any(word in label for word in ("прайс", "скачать", "download", "price")):
                return True
        if page.xpath(
            "//*[@data-price-list or @id='__NEXT_DATA__' or @id='__nuxt' or @id='app' or @id='root']"
        ):
            return True
        return cls.scripted_listing(page)

    @staticmethod
    def scripted_listing(page) -> bool:
        """Определяет, что сам список файлов загружается или создаётся скриптом."""
        for script in page.xpath("//script"):
            code = (script.text or "")[:65536]
            if re.search(r"price|прайс|\.xlsx|\.csv", code, re.I) and re.search(
                r"\bfetch\s*\(|createElement\s*\(|innerHTML|insertAdjacentHTML", code
            ):
                return True
        return False

    @contextmanager
    def browser(self, timeout):
        capabilities = {"browserName": "chrome", "goog:chromeOptions": {"args": _FLAGS}}
        with httpx.Client(base_url=self.grid, timeout=timeout, trust_env=False) as grid:
            response = grid.post("/session", json={"capabilities": {"alwaysMatch": capabilities}})
            response.raise_for_status()
            session = response.json()["value"]
            ident = session["sessionId"]
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.connect_over_cdp(
                        self.grid.replace("http", "ws", 1) + f"/session/{ident}/se/cdp",
                        timeout=timeout * 1000,
                    )
                    try:
                        yield browser
                    finally:
                        browser.close()
            finally:
                with suppress(httpx.HTTPError):
                    grid.delete(f"/session/{ident}", timeout=3)

    def authenticated_link(
        self, session, *, assets, captcha_sessions, login_url: str, publication: str, before_submit
    ) -> str:
        """Создаёт закрытый контекст на время одного штатного входа в кабинет."""
        state = CabinetNetwork(session, assets, captcha_sessions, login_url, publication)
        try:
            with self.browser(session.time_left()) as browser:
                context = browser.new_context(service_workers="block", accept_downloads=False)
                try:
                    context.route_web_socket("**/*", lambda socket: socket.close())
                    page = context.new_page()
                    context.route("**/*", lambda route: state.route(route, page.main_frame))
                    page.goto(login_url, wait_until="domcontentloaded", timeout=state.timeout())
                    state.check()
                    return session.adapter.discover(page, session, state, before_submit)
                finally:
                    context.close()
        except (BrowserError, httpx.HTTPError, KeyError, ValueError) as exc:
            state.check()
            if isinstance(exc, (SourceAccessError, SourceFormatError)):
                raise
            if isinstance(exc, BrowserError) and "Timeout" in type(exc).__name__:
                raise SourceAccessError("Истекло время этапа «" + state.stage + "»") from None
            raise BrowserUnavailable("Chromium недоступен для входа в кабинет") from None

    def discover(
        self,
        session,
        publication,
        series,
        initial: Listing,
        directory,
        max_bytes,
    ) -> Listing:
        try:
            with self.browser(session.time_left()) as browser:
                context = browser.new_context(service_workers="block", accept_downloads=False)
                try:
                    return self.read_page(
                        context,
                        session,
                        publication,
                        series,
                        initial,
                        directory,
                        max_bytes,
                    )
                finally:
                    context.close()
        except (BrowserError, httpx.HTTPError, KeyError, ValueError) as error:
            if isinstance(error, (SourceAccessError, SourceFormatError)):
                raise
            raise BrowserUnavailable(
                "Chromium недоступен для чтения динамической публикации. Повторите обновление"
            ) from None

    @staticmethod
    def read_page(context, session, publication, series, initial, directory, max_bytes):
        base = publication.file.url
        resources = 0
        remaining = 6_000_000
        clicked = False
        found = []
        context.add_init_script(path=Path(__file__).with_name("browser_download.js"))
        page = context.new_page()
        context.route_web_socket("**/*", lambda socket: socket.close())

        def route_request(route):
            nonlocal resources, remaining
            request = route.request
            url = request.url
            try:
                if request.method != "GET" or urlsplit(url).hostname not in session.hosts:
                    return route.abort()
                if url == base and request.resource_type == "document":
                    return route.fulfill(
                        body=publication.body,
                        content_type="text/html",
                        headers={"Content-Security-Policy": _CSP},
                    )
                if clicked and (
                    request.resource_type == "document"
                    or urlsplit(url).path.lower().rsplit(".", 1)[-1] in FORMATS
                ):
                    found.append(url)
                    return route.abort()
                if (
                    request.resource_type not in {"script", "xhr", "fetch", "stylesheet"}
                    or supplier_origin(url) != supplier_origin(base)
                    or resources >= 32
                    or remaining <= 0
                ):
                    return route.abort()
                resources += 1
                with session.response(url) as (upstream, final):
                    if (
                        supplier_origin(final) != supplier_origin(base)
                        or upstream.status_code != 200
                    ):
                        return route.abort()
                    mime = upstream.headers.get("content-type", "application/octet-stream")
                    if clicked and (
                        "attachment" in upstream.headers.get("content-disposition", "").lower()
                        or any(
                            t in mime.lower()
                            for t in ("excel", "spreadsheet", "csv", "pdf", "octet-stream")
                        )
                    ):
                        found.append(final)
                        return route.abort()
                    body = b"".join(session.chunks(upstream, min(remaining, 2_000_000)))
                    remaining -= len(body)
                return route.fulfill(body=body, content_type=mime)
            except (SourceAccessError, SourceFormatError):
                return route.abort()

        context.route("**/*", route_request)
        page.goto(base, wait_until="domcontentloaded", timeout=session.time_left() * 1000)

        def rendered():
            page.locator(_SELECTOR).evaluate_all(
                "(nodes) => nodes.slice(0,1800).forEach((n,i) => n.dataset.ppcAction = String(i))"
            )
            html = page.content()
            if len(html) > 2_000_000:
                raise SourceFormatError("Динамическая страница превышает допустимый размер", 200)
            return listing(
                document(html.encode()),
                base,
                series,
                actions=True,
                hosts=session.hosts,
            )

        until = monotonic() + min(5, session.time_left())
        last, stable = None, 0
        while True:
            links = rendered()
            if links.files and links == last:
                stable += 1
            else:
                stable = 0
            if stable >= 3 or monotonic() >= until:
                break
            last = links
            page.wait_for_timeout(220)
        if not links.files:
            return Listing(initial.files, list(dict.fromkeys(links.pages + initial.pages)))
        selected = latest(links.files, session.modified)
        if not selected.action:
            return links
        clicked = True
        old_urls = {i.url for i in links.files if i.url}
        page.evaluate("window.ppcCaptureDownload = true")
        control = page.locator(f'[data-ppc-action="{int(selected.action)}"]')
        control.click(timeout=session.time_left() * 1000, no_wait_after=True)
        until = monotonic() + min(5, session.time_left())
        while not found and monotonic() < until:
            page.wait_for_timeout(200)
            if meta := page.evaluate(
                "() => window.ppcDownloaded && [window.ppcDownloaded.blob.size, window.ppcDownloaded.name]"
            ):
                target, name = save_blob(page, meta, directory, max_bytes, session)
                return Listing(
                    [
                        Candidate(
                            base, selected.day, selected.priority, local_file=target, filename=name
                        )
                    ],
                    links.pages,
                )
            if not found and (
                urls := [i for i in rendered().files if i.url and i.url not in old_urls]
            ):
                return Listing(urls, links.pages)
        if not found:
            raise SourceFormatError("Кнопка прайса не предоставила адрес файла", 200)
        return Listing(
            [Candidate(url, selected.day, selected.priority) for url in dict.fromkeys(found)],
            links.pages,
        )


def save_blob(page, meta, directory: Path, max_bytes, session):
    size, name = meta
    if not isinstance(size, int) or not 0 < size <= max_bytes:
        raise SourceAccessError("Файл браузера превышает допустимый размер", 200)
    target = directory / uuid4().hex
    with target.open("xb") as output:
        for start in range(0, size, 65536):
            session.time_left()
            data = page.evaluate(
                """async start => {
                const buffer = await window.ppcDownloaded.blob.slice(start, start+65536).arrayBuffer();
                return btoa(String.fromCharCode(...new Uint8Array(buffer)));
            }""",
                start,
            )
            if not isinstance(data, str) or len(data) > 88000:
                raise SourceFormatError("Неверный размер фрагмента файла", 200)
            chunk = b64decode(data, validate=True)
            if len(chunk) != min(65536, size - start):
                raise SourceFormatError("Неполный файл браузера", 200)
            output.write(chunk)
    return target, name if isinstance(name, str) and name else "price"
