# app/infrastructure/sources/auth/vseinstrumenti.py
"""Штатный вход по паролю и получение ссылки прайса из кабинета ВсеИнструменты.ру."""

import re
from time import monotonic
from urllib.parse import urljoin, urlsplit

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.application.supplier_profiles import VI_EXPORT, VI_HOST, VI_PATH, vi_cabinet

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
    if loc.scheme == "https" and loc.netloc.lower().removesuffix(":443") in HOSTS:
        path = "/".join(p if p in _PUBLIC_SEGMENTS else "…" for p in loc.path.split("/", 12))
        address = f"https://{loc.hostname}{path or '/'}"
    return SourceAccessError(
        f"Поставщик вернул HTTP {status} · {method} {address} · тип ресурса {resource_type}", status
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


def price_link(page):
    """Использует стабильный атрибут скачивания, сохраняя резерв по доступному имени."""
    return (
        page.locator('a[data-qa="download-file"]')
        .or_(page.get_by_role("link", name=re.compile(r"^Скачать прайс[- ]лист$", re.I)))
        .first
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
                if control.is_visible():
                    return n
            page.wait_for_timeout(100)
        state.check()
        if otp.is_visible():
            raise SourceAccessError("Поставщик требует второй фактор, вход по паролю недоступен")
        raise SourceAccessError("Кабинет: не подтверждён этап «" + state.stage + "»")

    creds = session.credentials
    login = page.locator(
        'input[autocomplete="username"]:visible,input[type="email"]:visible,input[type="tel"]:visible,input[name="login"]:visible,input[name="username"]:visible'
    ).first
    password = page.locator('input[type="password"]:visible').first
    otp = page.locator(
        'input[autocomplete="one-time-code"]:visible,input[name="otp"]:visible'
    ).first
    btn = action(r"^(?:Вход или регистрация|Войти в кабинет|Войти|Вход)$")
    choose = action(r"^(?:Войти по паролю|Вход по паролю)$")
    error = page.get_by_text(
        re.compile("неверн.{0,18}пароль|неправильн.{0,18}пароль|некорректн.{0,16}пароль", re.I)
    ).first
    link = price_link(page)
    first = wait_for(link, login, btn, otp)
    if first:
        if first == 3:
            raise SourceAccessError("Поставщик требует второй фактор")
        state.stage = "Открытие формы входа"
        if first == 2:
            btn.click(timeout=state.timeout())
        wait_for(login)
        before_submit()
        state.stage = "Отправка логина"
        login.fill(creds.username, timeout=state.timeout())
        action(r"^Продолжить$").click(timeout=state.timeout())
        state.stage = "Выбор входа по паролю"
        mode = wait_for(choose, password)
        if mode == 0:
            choose.click(timeout=state.timeout())
        wait_for(password)
        state.stage = "Отправка пароля"
        password.fill(creds.password, timeout=state.timeout())
        action(r"^Войти$").click(timeout=state.timeout())
        state.stage = "Подтверждение входа"
        account = page.get_by_role(
            "link", name=re.compile(r"^(?:Личный кабинет|Прайс-лист|Мой профиль)$", re.I)
        ).first
        exit_control = action(r"^Выйти$")
        result = wait_for(link, account, exit_control, error, otp)
        if result == 3:
            raise SourceAccessError("Поставщик отклонил пароль")
        if result == 4:
            raise SourceAccessError("После ввода пароля поставщик требует второй фактор")
        if not vi_cabinet(page.url) or not link.is_visible():
            state.stage = "Переход в кабинет"
            page.goto(state.publication, wait_until="domcontentloaded", timeout=state.timeout())
            wait_for(link)
    if not vi_cabinet(page.url):
        raise SourceAccessError("Авторизованная страница прайс-листа не подтверждена")
    target = urljoin(page.url, link.get_attribute("href", timeout=state.timeout()) or "")
    parsed = urlsplit(target)
    if (
        parsed.scheme != "https"
        or parsed.netloc.lower() not in {VI_EXPORT, VI_EXPORT + ":443"}
        or parsed.path.rstrip("/") != EXPORT_PATH.rstrip("/")
    ):
        raise SourceFormatError("Ссылка кабинета не указывает на выгрузку прайса")
    return target
