# app/infrastructure/sources/auth/vseinstrumenti.py
"""Штатный вход по паролю и получение ссылки прайса из кабинета ВсеИнструменты.ру."""

import re
from time import monotonic
from urllib.parse import urljoin, urlsplit

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.application.supplier_profiles import VI_EXPORT, VI_HOST, VI_PATH, vi_cabinet

LOGIN_URL = f"https://{VI_HOST}/"
ASSET_HOST = "cdn.vseinstrumenti.ru"
HOSTS = frozenset({VI_HOST, VI_EXPORT})
EXPORT_PATH = "/b2b_export/price/"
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


def safe_post(url: str) -> bool:
    """Разрешает POST формы входа исключительно на исходном HTTPS-сервере."""
    loc = urlsplit(url)
    return (
        loc.scheme == "https"
        and loc.hostname == VI_HOST
        and bool(_AUTH_PATH.search(loc.path))
        and not _UNRELATED.search(loc.path)
    )


def discover(page, session, state, before_submit) -> str:
    """Выполняет однократный вход, останавливаясь на отказе, CAPTCHA или обязательном втором факторе."""

    def action(pattern):
        label = re.compile(pattern, re.I)
        return (
            page.get_by_role("button", name=label).or_(page.get_by_role("link", name=label)).first
        )

    def wait_for(*controls):
        stop = monotonic() + min(8, session.time_left())
        while monotonic() < stop:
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

    def action_in(container, caption):
        return container.get_by_text(caption, exact=True).filter(visible=True).first

    creds = session.credentials
    entry = page.locator('button[data-qa="login-and-registration"]:visible')
    title = page.get_by_text("Вход или регистрация", exact=True).filter(visible=True).first
    # Область формы задают её видимый заголовок, поле и кнопка продолжения.
    identity_form = title.locator(
        "xpath=ancestor::*[.//input[not(@type='hidden')] and .//*[normalize-space(text())='Продолжить']][1]"
    )
    next_button = action_in(identity_form, "Продолжить")
    email_phone = re.compile(r"^Email\s*/\s*телефон$", re.I)
    login = (
        identity_form.get_by_label(email_phone)
        .or_(identity_form.get_by_role("textbox"))
        .filter(visible=True)
    )
    password = page.locator('input[type="password"]:visible')
    otp = (
        page.locator('input[autocomplete="one-time-code"]:visible')
        .or_(
            page.get_by_text(
                re.compile(
                    r"введите\s+код|код\s+(?:из|отправлен|подтверждения)|отправили.{0,24}код", re.I
                )
            ).filter(visible=True)
        )
        .first
    )
    choose = action_in(page, "Войти по паролю")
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
            .filter(has_not=title)
            .filter(has_not=password)
            .filter(has_not=otp)
        )

    logout = action(r"^Выйти$")
    dashboard = page.locator('header a[href="/user/dashboard/"]:visible')
    first = wait_for(entry, signed_in(logout))
    if first == 0:
        # Ссылка, доступная гостю до входа, не подтверждает смену сессии.
        account = signed_in(logout if dashboard.count() else logout.or_(dashboard))
        state.stage = "Открытие формы входа"
        state.login_active = True
        entry.click(timeout=state.timeout())
        wait_for(title)
        wait_for(login)
        state.stage = "Отправка логина"
        before_submit()
        login.fill(creds.username, timeout=state.timeout())
        next_button.click(timeout=state.timeout())

        state.stage = "Ожидание формы ввода кода"
        wait_for(otp)
        state.stage = "Выбор входа по паролю"
        wait_for(choose)
        choose.click(timeout=state.timeout())
        wait_for(password)
        state.stage = "Отправка пароля"
        password.fill(creds.password, timeout=state.timeout())
        password_form = password.locator(
            "xpath=ancestor::*[.//*[normalize-space(text())='Войти']][1]"
        )
        action_in(password_form, "Войти").click(timeout=state.timeout())
        state.stage = "Подтверждение входа"
        result = wait_for(error, otp, account)
        if result == 0:
            raise SourceAccessError("Поставщик отклонил пароль")
        if result == 1:
            raise SourceAccessError("После ввода пароля поставщик требует второй фактор")

    state.login_active = False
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
