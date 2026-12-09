# app/infrastructure/sources/auth/vseinstrumenti.py
"""Штатный вход по паролю и получение ссылки прайса из кабинета ВсеИнструменты.ру."""

import re
from contextlib import contextmanager
from math import ceil
from time import monotonic
from urllib.parse import parse_qsl, unquote, unquote_plus, urljoin, urlsplit

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.application.supplier_enrichment import supplier_url
from app.application.supplier_profiles import VI_EXPORT, VI_HOST, VI_PATH, vi_cabinet

LOGIN_URL = f"https://{VI_HOST}/"
ASSET_HOST = "cdn.vseinstrumenti.ru"
CAPTCHA_HOST = "smartcaptcha.yandexcloud.net"
CAPTCHA_HOSTS = frozenset({CAPTCHA_HOST, "smartcaptcha.cloud.yandex.ru"})
CAPTCHA_FRAME_SOURCES = " ".join(f"https://{host}" for host in sorted(CAPTCHA_HOSTS))
_CAPTCHA_DOCUMENT = re.compile(r"/backend(?:\.[A-Za-z0-9_-]{1,64})?\.html")
_CAPTCHA_OPTIONS = {
    "sitekey",
    "theme",
    "hl",
    "host",
    "href",
    "test",
    "webview",
    "hideChallengeContainer",
}
HOSTS = frozenset({VI_HOST, VI_EXPORT})
EXPORT_PATH = "/b2b_export/price/"
_ACTION_INTERVAL_SECONDS = 3.0
_AUTH_PATH = re.compile(
    r"(?:^|/)(?:auth(?:entication|orization)?|login|sign-in|signin)(?:/|$)", re.I
)
_UNRELATED = re.compile(
    r"(?:^|/)(?:orders?|cart|basket|checkout|register|registration|reset|recover|logout|settings|profile|change-password)(?:/|$)",
    re.I,
)

# Только названия публичных маршрутов можно сохранять в журнале и карточке источника.
_PUBLIC_SEGMENTS = frozenset(
    {
        *VI_PATH.split("/"),
        *EXPORT_PATH.split("/"),
        "robots.txt",
        "api",
        "v1",
        "v2",
        "auth",
        "authentication",
        "authorization",
        "login",
        "sign-in",
        "signin",
        "password",
        "download",
        "static",
        "assets",
        "js",
        "css",
        "login.js",
        "app.js",
        "main.js",
        "app.css",
    }
)


def http_failure(status: int, method: str, url: str, resource_type: str) -> SourceAccessError:
    """Описывает фактический отказ. Подписанные параметры и динамические части пути скрыты."""
    loc = urlsplit(url)
    address = "адрес скрыт"
    if loc.scheme == "https" and loc.netloc.lower().removesuffix(":443") in HOSTS | {ASSET_HOST}:
        path = "/".join(p if p in _PUBLIC_SEGMENTS else "…" for p in loc.path.split("/", 12))
        address = f"https://{loc.hostname}{path or '/'}"
    return SourceAccessError(
        f"Поставщик вернул HTTP {status} · {method} {address} · тип ресурса {resource_type}", status
    )


def asset_url(url: str) -> bool:
    """Разрешает только публичные файлы интерфейса и правила их CDN."""
    loc = urlsplit(url)
    return (
        loc.scheme == "https"
        and loc.netloc.lower() in {ASSET_HOST, ASSET_HOST + ":443"}
        and not loc.fragment
        and not loc.query
        and (loc.path == "/robots.txt" or loc.path.endswith((".js", ".mjs", ".css")))
    )


def captcha_url(url: str) -> bool:
    """Принимает только штатный HTTPS-узел iframe, без пользовательской части и иных портов."""
    if not supplier_url(url):
        return False
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.hostname in CAPTCHA_HOSTS


def captcha_loader(url: str) -> bool:
    """Страница кабинета может подключить только публичный загрузчик виджета."""
    if not captcha_url(url):
        return False
    parts = urlsplit(url)
    if parts.path != "/captcha.js":
        return False
    try:
        pairs = parse_qsl(
            parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=2
        )
    except ValueError:
        return False
    options = dict(pairs)
    return (
        len(pairs) == len(options)
        and options.keys() <= {"render", "onload"}
        and options.get("render", "onload") == "onload"
        and re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]{0,127}", options.get("onload", "_")) is not None
    )


def captcha_document(url: str) -> bool:
    """Версия статического документа меняется вместе с публикацией виджета."""
    if not captcha_url(url):
        return False
    parts = urlsplit(url)
    if not _CAPTCHA_DOCUMENT.fullmatch(parts.path):
        return False
    try:
        pairs = parse_qsl(
            parts.query,
            keep_blank_values=True,
            strict_parsing=True,
            max_num_fields=len(_CAPTCHA_OPTIONS),
        )
    except ValueError:
        return False
    options = dict(pairs)
    # Во внешний iframe попадают лишь публичные адреса кабинета без параметров сессии.
    return (
        len(pairs) == len(options)
        and options.keys() <= _CAPTCHA_OPTIONS
        and options.get("host", VI_HOST) == VI_HOST
        and options.get("href", LOGIN_URL) in {LOGIN_URL, f"https://{VI_HOST}{VI_PATH}"}
        and options.get("test", "false") == "false"
    )


def contains_credentials(value: str, credentials) -> bool:
    """Проверяет также URL, закодированный внутри параметра адреса iframe."""
    for _ in range(3):
        if any(
            secret and (secret in value or secret in unquote_plus(value))
            for secret in (credentials.username, credentials.password)
        ):
            return True
        decoded = unquote(value)
        if decoded == value:
            break
        value = decoded
    return False


def safe_post(url: str) -> bool:
    """Разрешает POST формы входа исключительно на исходном HTTPS-сервере."""
    loc = urlsplit(url)
    return (
        loc.scheme == "https"
        and loc.hostname == VI_HOST
        and bool(_AUTH_PATH.search(loc.path))
        and not _UNRELATED.search(loc.path)
    )


def observe_auth_policy(page, state) -> None:
    """Отличает блокировку iframe защиты браузером от HTTP-отказа поставщика."""

    def on_issue(event):
        details = event["issue"]["details"].get("contentSecurityPolicyIssueDetails", {})
        address = details.get("blockedURL", "")
        if (
            state.error is None
            and not state.authenticated
            and details.get("violatedDirective", "").partition(" ")[0] == "frame-src"
            and details.get("isReportOnly") is False
            and captcha_url(address)
        ):
            state.error = SourceAccessError(
                state.stage + " · Политика безопасности страницы заблокировала iframe SmartCaptcha"
            )

    def failed(request):
        if (
            state.error is None
            and not state.authenticated
            and request.resource_type == "document"
            and captcha_document(request.url)
            and request.failure == "net::ERR_BLOCKED_BY_RESPONSE"
        ):
            state.error = SourceAccessError(
                state.stage + " · Браузер заблокировал встраивание SmartCaptcha"
            )

    page.on("requestfailed", failed)
    # При блокировке до запроса Chromium сообщает о нарушении CSP через Audits.
    cdp = page.context.new_cdp_session(page)
    cdp.on("Audits.issueAdded", on_issue)
    cdp.send("Audits.enable")


def discover(page, session, state, before_submit) -> str:
    """Выполняет однократный вход, останавливаясь на отказе, CAPTCHA или обязательном втором факторе."""

    observe_auth_policy(page, state)

    def action(pattern):
        label = re.compile(pattern, re.I)
        return (
            page.get_by_role("button", name=label).or_(page.get_by_role("link", name=label)).first
        )

    def check_page():
        state.check()
        if (
            page.locator(
                '[data-sitekey]:visible, iframe[src*="captcha" i]:visible, [name="captcha"]:visible'
            ).count()
            or page.get_by_text(
                re.compile("подтвердите, что вы не робот|пройдите проверку CAPTCHA", re.I)
            ).first.is_visible()
        ):
            raise SourceAccessError("Вход остановлен: поставщик требует CAPTCHA")

    next_action = monotonic() + _ACTION_INTERVAL_SECONDS

    @contextmanager
    def interaction():
        """Даёт странице обработать предыдущее действие в пределах общего таймаута сессии."""
        nonlocal next_action
        check_page()
        delay = next_action - monotonic()
        if delay > 0:
            if delay >= session.time_left():
                raise SourceAccessError("Истекло время этапа «" + state.stage + "»")
            page.wait_for_timeout(ceil(delay * 1000))
            check_page()
        yield
        next_action = monotonic() + _ACTION_INTERVAL_SECONDS

    def wait_for(*controls):
        stop = monotonic() + min(8, session.time_left())
        while monotonic() < stop:
            check_page()
            for n, control in enumerate(controls):
                if control.count() > 1:
                    raise SourceAccessError(
                        f"На этапе «{state.stage}» найдено несколько элементов формы"
                    )
                if control.is_visible():
                    return n
            page.wait_for_timeout(100)
        state.check()
        if otp.is_visible():
            raise SourceAccessError("Поставщик требует второй фактор, вход по паролю недоступен")
        raise SourceAccessError("Кабинет: не подтверждён этап «" + state.stage + "»")

    creds = session.credentials
    entry = page.locator('button[data-qa="login-and-registration"]:visible')
    submit = 'button[type="submit"][data-qa="submit"]:visible'
    login = page.locator('input[data-qa="login"]:visible')
    password = page.locator('input[data-qa="password"][type="password"]:visible')
    # На обоих шагах кнопка submit принадлежит форме с видимым полем этого шага.
    forms = page.locator(".vertical-layout")
    next_button = forms.filter(has=login).locator(submit)
    password_button = forms.filter(has=password).locator(submit)
    otp = page.locator(
        'input[data-qa="email-code-input"]:visible, input[autocomplete="one-time-code"]:visible'
    ).first
    choose = page.locator('button[data-qa="email-code-password"]:visible')
    error = (
        page.get_by_text(
            re.compile("неверн.{0,18}пароль|неправильн.{0,18}пароль|некорректн.{0,16}пароль", re.I)
        )
        .filter(visible=True)
        .first
    )

    def signed_in(control):
        return (
            page.locator("body")
            .filter(has=control)
            .filter(has_not=entry)
            .filter(has_not=login)
            .filter(has_not=password)
            .filter(has_not=otp)
        )

    logout = action(r"^Выйти$")
    dashboard = page.locator('header a[href="/user/dashboard/"]:visible')
    account = signed_in(logout)
    first = wait_for(entry, account)
    if first == 0:
        # Ссылка, доступная гостю до входа, не подтверждает смену сессии.
        account = signed_in(logout if dashboard.count() else logout.or_(dashboard))
        state.stage = "Открытие формы входа"
        with interaction():
            state.login_active = True
            entry.click(timeout=state.timeout())
        wait_for(login)
        state.stage = "Отправка логина"
        with interaction():
            before_submit()
            login.fill(creds.username, timeout=state.timeout())
        with interaction():
            next_button.click(timeout=state.timeout())

        state.stage = "Ожидание формы ввода кода"
        wait_for(otp)
        state.stage = "Выбор входа по паролю"
        wait_for(choose)
        with interaction():
            choose.click(timeout=state.timeout())
        wait_for(password)
        state.stage = "Отправка пароля"
        with interaction():
            password.fill(creds.password, timeout=state.timeout())
        with interaction():
            password_button.click(timeout=state.timeout())
        state.stage = "Подтверждение входа"
        result = wait_for(error, otp, account)
        if result == 0:
            raise SourceAccessError("Поставщик отклонил пароль")
        if result == 1:
            raise SourceAccessError("После ввода пароля поставщик требует второй фактор")

    state.login_active = False
    with interaction():
        wait_for(account)
        state.authenticated = True
        state.stage = "Открытие раздела прайс-листа"
        page.goto(state.publication, wait_until="domcontentloaded", timeout=state.timeout())
    state.check()
    if not vi_cabinet(page.url):
        raise SourceAccessError("Авторизованная страница прайс-листа не подтверждена")
    state.stage = "Поиск ссылки скачивания"
    link = page.locator('a[data-qa="download-file"][href]:visible')
    wait_for(link)
    target = urljoin(page.url, link.get_attribute("href", timeout=state.timeout()) or "")
    parsed = urlsplit(target)
    if (
        parsed.scheme != "https"
        or parsed.netloc.lower() not in {VI_EXPORT, VI_EXPORT + ":443"}
        or parsed.path.rstrip("/") != EXPORT_PATH.rstrip("/")
    ):
        raise SourceFormatError("Ссылка кабинета не указывает на выгрузку прайса")
    return target
