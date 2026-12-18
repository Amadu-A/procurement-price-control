# app/infrastructure/sources/petrovich.py
"""Каталог СТД «Петрович». Единственный источник сведений — списки из реестра."""

import asyncio
import hashlib
import json
import logging
import re
import shutil
import socket
import tempfile
from collections import Counter
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from time import monotonic
from urllib.parse import unquote, urljoin, urlsplit
from uuid import UUID

import httpx
from lxml import html
from playwright.async_api import Error as BrowserError
from playwright.async_api import TimeoutError as BrowserTimeout
from playwright.async_api import async_playwright

from app.application.source_ports import SourceAccessError, SourceFormatError, SourcePriceList
from app.domain.xlsx_profile import normalize_unit
from app.infrastructure.sources.browser import _FLAGS
from app.infrastructure.sources.http import PinnedTransport, retry_delay

logger = logging.getLogger(__name__)
SITE = "https://petrovich.ru/"
KEY = "petrovich"
REGISTRY = Path("examples/petrovich_reestr.json")
VERSION = "petrovich-list-1"
GOLD = "Gold · только для владельца карты"
ROOT = "#product-list-content"
CONTENT = ROOT + " > div.ptui_loadable-content.ptui_loadable-content--part_root.catalog-loader"
CARD = '[data-test="catalog-listing-item"][data-item-code]'
NEXT = '#catalog-pagination [data-test="products-next-button"]'


@dataclass(frozen=True)
class Category:
    external_id: str
    name: str
    url: str
    path: tuple[str, ...]
    parent: bool = False


def registry(path: Path = REGISTRY) -> tuple[dict, list[Category]]:
    data = path.read_bytes()
    obj = json.loads(data)
    if obj["source"]["key"] != KEY or obj["complete"] is not False:
        raise SourceFormatError("Неверный реестр Петровича")
    seen = set()
    categories = []

    def visit(nodes, parents):
        for node in nodes:
            ident, name, url = str(node["external_id"]), node["name"], node["source_url"]
            if (
                not re.fullmatch(r"[0-9]+", ident)
                or not name.strip()
                or url != SITE + f"catalog/{ident}/"
            ):
                raise SourceFormatError("Неверная категория Петровича")
            branch = (*parents, name)
            if ident not in seen:
                seen.add(ident)
                categories.append(Category(ident, name, url, branch, bool(node["children"])))
            visit(node["children"], branch)

    visit(obj.pop("nodes"), ())
    if not seen:
        raise SourceFormatError("Пустой реестр")
    return dict(
        obj,
        sha256=hashlib.sha256(data).hexdigest(),
        categories=len(seen),
        parents=sum(c.parent for c in categories),
    ), categories


def profile(meta, region="Москва"):
    return dict(
        code=KEY,
        adapter=KEY,
        kind="web",
        name="Петрович · каталог сайта",
        url=SITE + "catalog/",
        enabled=True,
        full_catalog=False,
        refresh_interval_hours=168,
        refresh_time="00:05",
        refresh_weekday=5,
        config=dict(
            parser=KEY,
            listing=True,
            structured_only=True,
            registry=meta,
            price_region=region,
            respect_robots_txt=False,
            pricing={"purchase_price_field": "retail_price"},
        ),
    )


def clean(value):
    return " ".join((value or "").split())


def content(node, key):
    parts = node.xpath(".//*[@data-test=$key]", key=key)
    return clean(parts[0].text_content()) if parts else ""


def money(node, key):
    prices = node.xpath(".//*[@data-test=$key]", key=key)
    values = set()
    for block in prices:
        if block.xpath("""ancestor-or-self::*[self::s or self::del or self::strike or
            @data-line-through='true' or @data-line-through-only-digits='true'
            or contains(@style,'line-through') or @hidden or @aria-hidden='true']"""):
            continue
        texts = block.xpath(
            ".//*[contains(concat(' ',normalize-space(@class),' '),' price-r__text ')]"
        )
        if not texts and clean(block.text_content()) not in ("", "—", "Нет цены", "По запросу"):
            raise SourceFormatError(f"Изменилась разметка {key}")
        for span in texts:
            if span.xpath(
                ".//s|.//del|.//strike|ancestor::s|ancestor::del|ancestor::strike"
            ) or "line-through" in span.get("style", ""):
                continue
            raw = clean(span.text_content()).removesuffix("₽").strip()
            if raw in ("", "—", "-", "По запросу"):
                continue
            if not re.fullmatch(r"(?:\d{1,15}|\d{1,3}(?: \d{3}){1,4})(?:[,.]\d{1,2})?", raw):
                raise SourceFormatError(f"Некорректная цена {key}")
            amount = Decimal(raw.replace(" ", "").replace(",", "."))
            if amount:
                values.add(amount)
    if len(values) > 1:
        raise SourceFormatError(f"Несколько активных цен {key}")
    return format(values.pop(), ".2f") if values else None


def parameters(node):
    pairs = []
    for field in node.xpath(".//*[@data-test='product-description']/span"):
        name = clean(field.text_content()).removesuffix(":").rstrip()
        value = field.tail or ""
        for sibling in field.itersiblings():
            if sibling.tag in ("br", "span"):
                break
            value += sibling.text_content() + (sibling.tail or "")
        if name and clean(value):
            pairs.append({"name": name, "value": clean(value)})
    return pairs


_UNITS = {
    "штуку": "шт.",
    "штука": "шт.",
    "метр": "м",
    "погонный метр": "м",
    "квадратный метр": "м²",
    "м2": "м²",
    "кубический метр": "м³",
    "м3": "м³",
    "упаковку": "уп.",
    "упаковка": "уп.",
    "рулон": "рул.",
    "комплект": "компл.",
    "лист": "лист",
    "кг": "кг",
    "килограмм": "кг",
    "литр": "л",
    "пару": "пара",
}


def sale_unit(node):
    label = content(node, "price-type-text")
    units = node.xpath(
        ".//*[starts-with(@data-test,'product-units-') and @data-tab-active and not(contains(@data-test,'-content'))]"
    )
    selected = [u for u in units if u.get("data-tab-active") == "true"]
    if not selected and len(units) == 1 and units[0].get("data-tab-disabled") == "true":
        selected = units
    text = re.sub(r"^(?:цена\s+)?за\s*", "", label, flags=re.I).strip()
    if selected:
        text = clean(selected[0].text_content()) or text
    if not text:
        return label, None, None
    match = re.fullmatch(r"(?:(\d+(?:[,.]\d+)?)\s*)?(.+)", text)
    part = match[2].casefold()
    unit = _UNITS.get(part) or normalize_unit(part)
    if unit not in {*_UNITS.values(), "м", "т", "л", "м²", "м³", "м.п.", "пог. м"}:
        unit = None
    return "За " + text, unit, (match[1] or "1").replace(",", ".") if unit else None


def item(node):
    code = node.get("data-item-code", "")
    printed = content(node, "product-code")
    name = content(node, "product-title")
    if not re.fullmatch(r"[0-9]+", code) or (printed and printed != code) or not name:
        raise SourceFormatError("В списке отсутствует название или не совпадает код товара")
    links = node.xpath(".//*[@data-test='product-link']/@href") or node.xpath(
        ".//*[@data-test='product-title']/ancestor::a[1]/@href"
    )
    url = urljoin(SITE, links[0]).split("?")[0].split("#")[0] if links else None
    if url and url.rstrip("/") != SITE + "product/" + code:
        raise SourceFormatError(f"Ссылка не соответствует коду {code}")
    label, unit, quantity = sale_unit(node)
    params = parameters(node)
    retail = money(node, "product-retail-price")
    gold = money(node, "product-gold-price")
    if (
        not retail
        and not gold
        and not node.xpath(
            ".//*[@data-test='product-retail-price' or @data-test='product-gold-price' "
            "or @data-test='product-no-price' or @data-availability='unavailable']"
        )
        and not re.search(
            r"нет в наличии|по запросу|снят с продажи|нет цены", node.text_content(), re.I
        )
    ):
        raise SourceFormatError(f"Не подтверждено отсутствие цены у {code}")
    return dict(
        code=code,
        name=name,
        url=url,
        param=params,
        unit=unit,
        unit_label=label,
        price_quantity=quantity,
        observed_tariffs=[
            key
            for key in ("retail", "gold")
            if node.xpath(".//*[@data-test=$key]", key=f"product-{key}-price")
            or not (retail or gold)
        ],
        retail=retail,
        gold=gold,
    )


def row(data, index, config):
    """Проецируем артикул из самостоятельного поля, никогда из кода заказа."""
    params = {e["name"].casefold(): e["value"] for e in data["param"]}
    retail, gold = data["retail"], data["gold"]
    terms = {
        "retail_only": True,
        "price_labels": {"listed_price": "Розничная цена"},
        "region": config["price_region"],
        "unit_label": data["unit_label"],
    }
    if not data["unit"]:
        terms["unconfirmed_price_unit"] = True
    if gold:
        terms["additional_prices"] = {GOLD: gold}
        if org := config.get("gold_organization_guid"):
            terms["conditional_tariff"] = {"organization_guid": str(UUID(org)), "label": GOLD}
    article = params.get("артикул производителя") or params.get("артикул")
    pack = params.get("количество в упаковке", "")
    pack_match = re.fullmatch(r"(\d+)\s*шт\.?", pack, re.I) if data["unit"] == "шт." else None
    values = dict(
        name=data["name"],
        sku=data["code"],
        article=article,
        mpn=params.get("mpn") or params.get("артикул производителя"),
        brand=params.get("бренд") or params.get("торговая марка"),
        manufacturer=params.get("производитель"),
        model=params.get("модель"),
        series=params.get("серия"),
        size=params.get("размер"),
        info_url=data["url"],
        unit=data["unit"],
        price_unit=data["unit"],
        price_quantity=data["price_quantity"],
        pack_quantity=pack_match[1] if pack_match else None,
        currency="RUB",
        vat_mode="unknown",
        listed_price=retail,
        retail_price=retail,
        price_flags={"retail_price": "numeric" if retail or gold else "missing"},
        is_available_in_source=bool(retail or gold),
        category_path=data["category_path"],
    )
    return dict(
        source_key=data["code"],
        primary=True,
        row=index,
        sheet="Каталог",
        values=values,
        raw=dict(data, source_terms=terms),
    )


def page_number(category, url):
    if url == category.url:
        return 1
    match = re.fullmatch(re.escape(category.url) + r"\?p=([0-9]{1,6})", url)
    if not match:
        raise SourceFormatError("Переход вне категории из реестра")
    return int(match[1]) + 1


def pagination(fragment, category, number):
    """Номер в интерфейсе начинается с единицы, p и data-item-page — с нуля."""
    if not fragment:
        return None
    doc = html.fromstring(fragment)
    buttons = doc.xpath(".//*[@data-test='paginator-page-btn']")
    active = []
    following = {}
    for btn in buttons:
        label = clean(btn.text_content())
        if not label.isdecimal():
            continue
        pos = int(label)
        if (
            "page-active" in btn.get("class", "").split()
            or btn.get("aria-current") == "page"
            or ("disabled" in btn.attrib and not btn.get("href"))
        ):
            active.append(pos)
        if pos > number:
            following[pos] = btn.get("href")
    if buttons and active != [number]:
        raise SourceFormatError("Не подтверждён номер страницы")
    more = doc.xpath(".//*[@data-test='products-next-button']")
    enabled = [
        b
        for b in more
        if "disabled" not in b.attrib
        and b.get("aria-disabled") != "true"
        and "hidden" not in b.attrib
    ]
    href = following.get(number + 1) or next(
        (b.get("href") for b in enabled if b.get("href")), None
    )
    if href:
        url = urljoin(category.url, href)
        if page_number(category, url) != number + 1:
            raise SourceFormatError("Ссылка пропускает страницу")
        return url
    if enabled:
        return "button"
    if following or not (buttons or more):
        raise SourceFormatError("Не подтверждён конец пагинации")
    return None


def permitted(url, resource, navigation=None):
    """Документы строго по реестру. Ресурсы только с HTTPS-узлов самого магазина и его статики."""
    try:
        addr = urlsplit(url)
        host = addr.hostname or ""
        if addr.scheme != "https" or addr.port not in (443, None) or addr.username is not None:
            return False
    except ValueError:
        return False
    if not any(
        host == base or host.endswith("." + base) for base in ("petrovich.ru", "p-static.ru")
    ):
        return False
    path = unquote(unquote(addr.path)).lower().replace("\\", "/")
    if "/product/" in path or "robots.txt" in path or ".." in path:
        return False
    if resource == "document":
        return url == navigation
    return resource in {
        "stylesheet",
        "script",
        "image",
        "font",
        "xhr",
        "fetch",
        "other",
        "manifest",
    }


def allowed_redirect(url, destination):
    """По редиректу допустим тот же узел HTTPS и тот же номер страницы."""
    if not permitted(destination, "fetch"):
        return False
    old, new = urlsplit(url), urlsplit(destination)
    return (
        old.netloc == new.netloc
        and old.path.rstrip("/") == new.path.rstrip("/")
        and (
            old.query == new.query
            or old.path.startswith("/catalog/")
            and {old.query, new.query} == {"", "p=0"}
        )
    )


class Stop(SourceAccessError):
    """Общий отказ. Остановить весь обход и сохранить последнюю контрольную точку."""


class NavigationError(SourceFormatError):
    """Исчерпаны попытки при временной недоступности страницы."""


class Network:
    def __init__(self, timeout):
        self.timeout = timeout
        self.slots = asyncio.Semaphore(14)
        self.navigation = {}
        self.stopped = None
        self.report = Counter()
        self.documents = []
        self.failures = {}
        self.owner = None

    def request(self, url, method, headers, body, remaining=2):
        # Один запрос без автоматического следования Location. IP проверяет общий транспорт.
        with httpx.Client(
            transport=PinnedTransport(), timeout=self.timeout, trust_env=False
        ) as client:
            with client.stream(method, url, headers=headers, content=body) as response:
                status = response.status_code
                if status in (403, 429):
                    return status, dict(response.headers), b""
                if status in (301, 302, 303, 307, 308):
                    destination = urljoin(url, response.headers.get("location", ""))
                    if (
                        not remaining
                        or self.stopped
                        or method != "GET"
                        or not allowed_redirect(url, destination)
                        or url == destination
                    ):
                        raise SourceFormatError("Перенаправление вне разрешённого адреса", status)
                    return self.request(destination, method, headers, body, remaining - 1)
                data = bytearray()
                start = monotonic()
                for chunk in response.iter_bytes(65536):
                    if len(data) + len(chunk) > 12 * 1024**2 or monotonic() - start > self.timeout:
                        raise SourceFormatError("Превышен лимит загрузки ресурса")
                    data.extend(chunk)
                fields = {
                    k: v
                    for k, v in response.headers.items()
                    if k
                    not in (
                        "content-encoding",
                        "content-length",
                        "connection",
                        "transfer-encoding",
                        "link",
                        "set-cookie",
                    )
                }
                cookies = response.headers.get_list("set-cookie")
                if cookies:
                    fields["set-cookie"] = "\n".join(cookies)
                return status, fields, bytes(data)

    async def route(self, route):
        req = route.request
        try:
            page = req.frame.page
            typ = req.resource_type
            headers = await req.all_headers()
            if (
                self.stopped
                or req.method not in {"GET", "POST", "OPTIONS", "HEAD"}
                or not permitted(req.url, typ, self.navigation.get(page))
                or typ == "document"
                and (req.frame != page.main_frame or req.method != "GET")
                or "prefetch" in (headers.get("purpose", "") + headers.get("sec-purpose", ""))
            ):
                self.report["blocked"] += 1
                return await route.abort()
            async with self.slots:
                if self.stopped:
                    return await route.abort()
                if typ == "document":
                    self.documents.append(req.url)
                self.report[typ] += 1
                if "/product/" in unquote(urlsplit(req.url).path):
                    self.report["products"] += 1
                for field in ("host", "content-length", "accept-encoding", "connection"):
                    headers.pop(field, None)
                code, fields, data = await asyncio.to_thread(
                    self.request, req.url, req.method, headers, req.post_data_buffer
                )
                self.report[str(code)] += 1
                self.report["bytes"] += len(data)
                if self.stopped:
                    return await route.abort()
                if code in (403, 429):
                    addr = urlsplit(req.url)
                    path = (
                        addr.path if addr.path == "/__qrator/validate" or typ == "document" else ""
                    )
                    address = self.navigation.get(page, SITE)
                    self.stopped = Stop(
                        f"Петрович · HTTP {code} · {typ} · {req.method} {addr.hostname}{path} · {address}",
                        code,
                        temporary=False,
                        retry_after=retry_delay(fields["retry-after"])
                        if fields.get("retry-after")
                        else 0,
                    )
                    return await route.abort()
                # При 401 сервер может выдать исполняемую промежуточную страницу проверки.
                await route.fulfill(status=code, headers=fields, body=data)
        except (
            BrowserError,
            SourceAccessError,
            SourceFormatError,
            httpx.HTTPError,
            ValueError,
        ) as exc:
            self.report["failed"] += 1
            if req.resource_type == "document":
                if isinstance(exc.__cause__, socket.gaierror) and not self.stopped:
                    self.stopped = Stop("Петрович · ошибка DNS при открытии категории")
                self.failures[req.url] = (
                    exc
                    if isinstance(exc, (SourceAccessError, SourceFormatError))
                    else SourceAccessError(
                        "Ошибка получения страницы · " + type(exc).__name__,
                        temporary=isinstance(exc, (httpx.TimeoutException, httpx.NetworkError)),
                    )
                )
            with suppress(BrowserError):
                await route.abort()


_OWNER = re.compile(r"petrovich:([a-f0-9]{32}):([a-f0-9]{32})")


def artifact_path(owner):
    if not _OWNER.fullmatch(owner):
        raise SourceFormatError("Неверная метка сеанса каталога")
    return Path(tempfile.gettempdir()) / owner.replace(":", "-")


def remove_artifacts(path):
    if path and path.is_dir() and not path.is_symlink():
        try:
            shutil.rmtree(path)
        except OSError as exc:
            logger.warning("Отложена очистка каталога Playwright (%s)", type(exc).__name__)


@asynccontextmanager
async def tabs(grid, network):
    """Используем существующий изолированный Grid. CDP сам не продлевает сессию WebDriver."""
    url = grid.rstrip("/")
    caps = {"browserName": "chrome", "goog:chromeOptions": {"args": _FLAGS}}
    artifacts = artifact_path(network.owner) if network.owner else None
    if network.owner:
        caps["se:name"] = network.owner
        caps["goog:chromeOptions"]["args"] = [*_FLAGS, "--ppc-listing"]
    async with httpx.AsyncClient(base_url=url, timeout=network.timeout, trust_env=False) as client:
        response = await client.post("/session", json={"capabilities": {"alwaysMatch": caps}})
        response.raise_for_status()
        ident = response.json()["value"]["sessionId"]

        async def keep():
            while True:
                await asyncio.sleep(20)
                try:
                    (await client.get(f"/session/{ident}/window/handles")).raise_for_status()
                except httpx.HTTPError:
                    network.stopped = Stop("Прервана сессия Chromium")
                    return

        pulse = asyncio.create_task(keep())
        try:
            async with async_playwright() as pw:
                browser = await pw.chromium.connect_over_cdp(
                    url.replace("http", "ws", 1) + f"/session/{ident}/se/cdp",
                    timeout=network.timeout * 1000,
                    artifacts_dir=artifacts,
                )
                context = await browser.new_context(
                    service_workers="block", accept_downloads=False, locale="ru-RU"
                )
                try:
                    await context.route("**/*", network.route)
                    yield [await context.new_page()]
                finally:
                    for resource in (context, browser):
                        try:
                            async with asyncio.timeout(5):
                                await resource.close()
                        except (TimeoutError, BrowserError):
                            logger.warning("Завершение вкладки передано Grid")
        finally:
            pulse.cancel()
            with suppress(asyncio.CancelledError):
                await pulse
            try:
                await close_session(client, ident)
            except httpx.HTTPError:
                logger.warning("Grid не подтвердил закрытие каталога. Очистка будет повторена")
            finally:
                remove_artifacts(artifacts)


async def close_session(client, ident):
    if not re.fullmatch(r"[a-zA-Z0-9-]+", ident):
        raise SourceFormatError("Неверный идентификатор сеанса Grid")
    response = await client.delete(f"/session/{ident}", timeout=6)
    if response.status_code != 404:
        response.raise_for_status()


_OBSERVE = r"""([root, fallback, selector, final]) => {
    const visible = el => el && el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
    const find = (base, q) => Array.from(base.querySelectorAll(q)).filter(visible);
    const list = document.querySelector(fallback) || document.querySelector(root);
    const loader = document.querySelector(root) || list;
    const cards = list ? Array.from(list.querySelectorAll(selector)) : [];
    const captcha = find(document, '[data-test="captcha"],iframe[src*="captcha"],#captcha,form[action*="captcha"]').length > 0
        || /captcha|подтвердите,? что вы (не робот|человек)/i.test(document.title)
        || (!cards.length && /введите код с картинки|вы не робот|подтвердите,? что вы человек/i.test(document.body?.innerText || ''));
    const refused = !cards.length && /доступ (временно )?(ограничен|запрещен)|access denied/i.test(document.title + ' ' + document.body?.innerText);
    if (refused) return {refused};
    if (!final) {
        if (cards.length) cards[cards.length - 1].scrollIntoView({block:'end'});
        return {captcha, count:cards.length};
    }
    const header = document.querySelector('header') || document;
    const cities = find(header, '[data-test*="city"], [data-test*="region"], [data-test*="location"], [class*="city-name"],[class*="city-select"]')
        .map(n => n.innerText?.trim()).filter(t=>t && t.length <= 100);
    const pages = document.querySelector('#catalog-pagination');
    const area = document.querySelector('main') || document.body;
    const found = area?.innerText.match(/найдено\s*:?\s*(\d+(?:[ \u00a0\u202f]\d{3})*)/i);
    const total = found ? Number(found[1].replace(/\s/g,'')) : null;
    return {captcha, cities, total,
        busy:!!loader && (loader.getAttribute('aria-busy')==='true' || loader.matches('.ptui_loadable-content--loading_true,.ptui_loadable-content--loading')
            || find(list,'[aria-busy="true"],[data-test="loader"],.ptui_loadable-content__loader,.ptui_spinner').length > 0),
        cards:cards.map(c => c.outerHTML),
        pagination:pages?.outerHTML || '',
        empty:!!area && /товаров (по вашему запросу )?не найдено|в (этом разделе|этой категории) (пока )?нет товаров/i.test(area.innerText),
        children:!!area && find(area,'[data-test*="subcategor"] a[href^="/catalog/"], [data-test*="categor"] a[href^="/catalog/"]').length > 0
    };
}"""


async def observe(page, seconds, network):
    start = monotonic()
    while True:
        if network.stopped:
            raise network.stopped
        final = monotonic() - start >= seconds
        try:
            data = await page.evaluate(_OBSERVE, [CONTENT, ROOT, CARD, final])
        except BrowserError:
            if final or page.is_closed():
                raise
            data = {}
        if network.stopped:
            raise network.stopped
        if data.get("refused"):
            raise Stop("Петрович · страница отказа в доступе")
        if data.get("captcha"):
            raise Stop("Петрович · сайт запросил CAPTCHA")
        if final:
            return data
        await asyncio.sleep(min(0.45, max(0, seconds - (monotonic() - start))))


def extract(data, category, number, region, previous):
    if data["busy"]:
        raise SourceFormatError("Не завершилась загрузка списка")
    cities = {clean(line).casefold() for city in data["cities"] for line in city.splitlines()}
    if region.casefold() not in cities:
        raise Stop(f"Не подтверждён регион цен «{region}»")
    if not data["cards"]:
        if number == 1 and not data["pagination"]:
            if data["empty"]:
                return "empty", None, []
            if category.parent and data["children"]:
                return "children", None, []
        raise SourceFormatError("Нет подтверждённого списка товаров")
    following = pagination(data["pagination"], category, number)
    items = []
    for fragment in data["cards"]:
        node = html.fromstring(fragment)
        marker = node.get("data-item-page")
        if marker is not None and marker.isdecimal() and int(marker) < number - 1:
            continue
        if marker != str(number - 1):
            raise SourceFormatError("Номер data-item-page расходится со страницей")
        items.append(item(node))
    codes = {i["code"] for i in items}
    if not codes or codes <= previous:
        raise SourceFormatError("Повтор списка без продвижения")
    return "products", following, items


class Crawl:
    """Одна рабочая вкладка. Переход возможен только после фиксации предыдущей страницы."""

    def __init__(self, network, region, save, limit=None, *, before=None):
        self.network = network
        self.region = region
        self.save = save
        self.limit = limit
        self.before = before
        self.page_total = None

    async def open(self, page, category, number, target, previous):
        network = self.network
        if network.stopped:
            raise network.stopped
        timeout = network.timeout * 1000
        response = None
        if target == "button":
            network.navigation[page] = category.url + f"?p={number - 1}"
            await page.locator(NEXT).click(timeout=timeout)
        else:
            if page_number(category, target) != number:
                raise SourceFormatError("Разрыв последовательности страниц")
            network.navigation[page] = target
            network.failures.pop(target, None)
            try:
                response = await page.goto(target, wait_until="commit", timeout=timeout)
            except BrowserError:
                if target in network.failures:
                    raise network.failures.pop(target) from None
                raise
            if not response or response.status not in (200, 401):
                status = response.status if response else None
                if status in (403, 429):
                    raise Stop(
                        f"HTTP {status}",
                        status,
                        temporary=False,
                        retry_after=retry_delay(response.headers.get("retry-after")),
                    )
                raise SourceAccessError(f"Страница каталога · HTTP {status}", status)
        try:
            async with asyncio.timeout(network.timeout + 10):
                data = await observe(page, 10 if number == 1 else 6, network)
        except TimeoutError:
            raise SourceAccessError("Исчерпано время ожидания DOM", temporary=True) from None
        if network.stopped:
            raise network.stopped
        if (
            response
            and response.status == 401
            and not (data["cards"] or data["empty"] or data["children"])
        ):
            raise Stop(
                "Петрович · HTTP 401 · проверка не открыла каталог",
                401,
                retry_after=retry_delay(response.headers.get("retry-after"))
                if response.headers.get("retry-after")
                else 0,
            )
        self.page_total = data.get("total")
        actual = page_number(category, page.url)
        if actual != number and not (target == "button" and actual < number):
            raise SourceFormatError("Изменился адрес категории")
        return extract(data, category, number, self.region, previous)

    async def fetch(self, page, category, number, target, previous):
        self.requested_url = page.url if target == "button" else target
        for attempt in range(3):
            if self.network.stopped:
                raise self.network.stopped
            if self.before:
                await self.before(category, number, target)
            self.page_total = None
            try:
                return await self.open(page, category, number, target, previous)
            except (BrowserError, SourceAccessError) as error:
                if self.network.stopped:
                    raise self.network.stopped from None
                if isinstance(error, Stop):
                    raise
                if page.is_closed():
                    raise Stop("Прервана вкладка Chromium") from None
                if (
                    target == "button"
                    or attempt == 2
                    or (isinstance(error, SourceAccessError) and not error.temporary)
                ):
                    failure = (
                        NavigationError
                        if isinstance(error, BrowserError) or error.temporary
                        else SourceFormatError
                    )
                    raise failure(
                        "Таймаут навигации"
                        if isinstance(error, BrowserTimeout)
                        else "Ошибка навигации Chromium"
                        if isinstance(error, BrowserError)
                        else str(error)
                    ) from None
                await asyncio.sleep(2**attempt)

    async def collect(self, page, category, history):
        resume = len(history) + 1
        # DOM кнопки не сохраняется. Восстанавливаем его от начала, сверяя уже принятые страницы.
        replay = history and history[-1]["next"] == "button"
        start = 1 if replay else resume
        target = category.url if start == 1 else history[-1]["next"]
        previous = {code for entry in history[: start - 1] for code in entry["codes"]}
        total = history[-1].get("total") if history else None
        for number in range(start, 100001):
            state, following, items = await self.fetch(page, category, number, target, previous)
            codes = [p["code"] for p in items]
            previous.update(codes)
            if self.page_total is not None:
                if total is not None and self.page_total != total:
                    raise SourceFormatError("Число товаров изменилось во время обхода")
                total = self.page_total
            if total is not None and (
                len(previous) > total or not following and len(previous) != total
            ):
                raise SourceFormatError(
                    f"В разделе заявлено {total}, получено {len(previous)} кодов"
                )
            if number < resume:
                if set(codes) != set(history[number - 1]["codes"]) or not following:
                    raise SourceFormatError(
                        "Содержимое раздела изменилось при восстановлении кнопки"
                    )
            else:
                stamp = datetime.now(UTC).isoformat()
                for product in items:
                    product.update(
                        category=category.external_id,
                        category_path=category.path,
                        category_url=category.url,
                        page=number,
                        observed_at=stamp,
                        region=self.region,
                    )
                entry = dict(
                    number=number,
                    state=state,
                    next=following,
                    codes=codes,
                    observed_at=stamp,
                    url=page.url,
                    total=total,
                )
                await self.save(category.external_id, entry, items)
                history.append(entry)
            if not following or self.limit and number >= self.limit:
                return
            target = following
        raise SourceFormatError("Превышено число страниц категории")

    async def run(self, pages, categories, checkpoints):
        page = pages[0]
        consecutive = 0
        for category in categories:
            history = checkpoints.setdefault(category.external_id, [])
            if history and not history[-1]["next"]:
                continue
            try:
                await self.collect(page, category, history)
                consecutive = 0
            except Stop as exc:
                self.network.stopped = exc
                raise
            except SourceFormatError as exc:
                if self.network.stopped:
                    raise self.network.stopped from None
                consecutive = consecutive + 1 if isinstance(exc, NavigationError) else 0
                if consecutive >= 3:
                    raise Stop(f"Три раздела подряд недоступны · {exc}") from None
                entry = dict(
                    number=len(history) + 1,
                    state="error",
                    next=None,
                    codes=[],
                    url=self.requested_url,
                    error=str(exc),
                )
                await self.save(category.external_id, entry, [])
                history.append(entry)


class Rows:
    def __init__(self, path, config):
        self.path, self.config = path, config

    def __iter__(self):
        with self.path.open(encoding="utf-8") as stream:
            next(stream)
            for i, line in enumerate(stream, 1):
                yield row(json.loads(line), i, self.config)


def consolidate(records):
    """Вход отсортирован по времени, каждая строка уже проверена. Отсутствие цены явно."""
    last = records[-1].copy()
    last["categories"] = list(dict.fromkeys(r["category"] for r in records))
    last["locations"] = [
        {k: r[k] for k in ("category_url", "page", "observed_at")} for r in records
    ]
    conflicts = {}
    for tariff in ("retail", "gold"):
        # Пропуск блока тарифа в другой категории отличается от явно снятой цены.
        for r in reversed(records):
            if (r.get("unit"), r.get("price_quantity")) != (
                last.get("unit"),
                last.get("price_quantity"),
            ):
                break
            if tariff in r.get("observed_tariffs", ("retail", "gold")):
                last[tariff] = r[tariff]
                break
        amounts = list(dict.fromkeys(r[tariff] for r in records if r[tariff]))
        if len(amounts) > 1:
            conflicts[tariff] = amounts
    if conflicts:
        last["price_conflicts"] = conflicts
    return last


class Petrovich:
    def __init__(self, store, grid, timeout, region, gold_org):
        self.region, self.gold_org = region, str(gold_org)
        self.store, self.grid, self.timeout = store, grid, timeout

    async def cleanup(self):
        """Удаляем только сеансы этого источника после отзыва их конкретной аренды."""
        for path in Path(tempfile.gettempdir()).glob("petrovich-*-*"):
            owner = _OWNER.fullmatch(path.name.replace("-", ":"))
            if (
                owner
                and path == artifact_path(owner[0])
                and await self.store.orphaned(UUID(owner[1]), UUID(owner[2]))
            ):
                remove_artifacts(path)
        async with httpx.AsyncClient(
            base_url=self.grid.rstrip("/"), timeout=5, trust_env=False
        ) as client:
            response = await client.get("/status")
            response.raise_for_status()
            for node in response.json()["value"]["nodes"]:
                for slot in node["slots"]:
                    session = slot.get("session") or {}
                    name = session.get("capabilities", {}).get("se:name", "")
                    owner = _OWNER.fullmatch(str(name))
                    if owner and await self.store.orphaned(UUID(owner[1]), UUID(owner[2])):
                        await close_session(client, session["sessionId"])

    async def register(self):
        if not REGISTRY.is_file():
            if await self.store.configured(KEY):
                raise SourceFormatError("В образе нет реестра подключённого каталога Петровича")
            return None
        meta, _ = registry()
        settings = profile(meta, self.region)
        settings["config"]["gold_organization_guid"] = self.gold_org
        return await self.store.register(KEY, "СТД «Петрович»", SITE, settings)

    async def snapshot(self, job, source, path, progress):
        meta, categories = registry()
        config = source["config"]
        region = config.get("price_region") or "Москва"
        if config["registry"]["sha256"] != meta["sha256"] or source["full_catalog"]:
            raise SourceFormatError("Изменились реестр или профиль неполного каталога")
        checkpoints = await self.store.checkpoints(job)
        network = Network(self.timeout)
        network.owner = f"petrovich:{job['id'].hex}:{job['lease_token'].hex}"
        seen = set()
        counts = Counter(
            categories=len(categories),
            failed_categories=0,
            completed=0,
            unique_codes=0,
            pages=0,
            duplicates=0,
        )
        failures = []
        current = {}

        def record(entry, earlier):
            if entry["state"] == "error":
                counts["failed_categories"] += 1
                if len(failures) < 12:
                    failures.append(
                        {"url": entry["url"], "page": entry["number"], "error": entry["error"]}
                    )
                return
            counts["pages"] += 1
            if entry["next"]:
                return
            counts["completed"] += 1
            counts[entry["state"] + "_categories"] += 1
            # В публикацию и итоговое число кодов входят лишь полностью пройденные разделы.
            for mark in (*earlier, entry):
                counts["duplicates"] += len(mark["codes"]) + len(seen)
                seen.update(mark["codes"])
                counts["duplicates"] -= len(seen)
            counts["unique_codes"] = len(seen)

        for history in checkpoints.values():
            if history:
                counts["pages"] += len(history) - 1
                record(history[-1], history[:-1])

        def status(stage):
            return dict(
                counts,
                **current,
                stage=stage,
                region=region,
                incomplete=bool(failures),
                failures=failures,
                network=dict(network.report),
                elapsed_seconds=int((datetime.now(UTC) - job["started_at"]).total_seconds()),
            )

        async def before(category, number, target):
            await self.store.heartbeat(job)
            current.update(
                current_category=category.external_id,
                current_page=number,
                current_url=category.url if target == "button" else target,
            )
            await progress(job, **status("Открытие страницы каталога"))

        async def save(key, entry, items):
            current.update(current_url=entry["url"])
            record(entry, checkpoints[key])
            await self.store.save(job, key, entry, items, status("Сбор страниц каталога"))

        await progress(job, **status("Открытие каталога"))
        if counts["completed"] + counts["failed_categories"] < len(categories):
            try:
                async with tabs(self.grid, network) as pages:
                    await Crawl(network, region, save, before=before).run(
                        pages, categories, checkpoints
                    )
            except Stop as exc:
                await self.store.blocked(job, exc, network.report)
                raise
            except (BrowserError, httpx.HTTPError) as exc:
                raise SourceAccessError("Прервано соединение с Chromium", temporary=True) from exc
        if not seen:
            raise SourceFormatError("Нет подтверждённых товаров. Предыдущий каталог сохранён")
        seen.clear()
        checkpoints.clear()
        await progress(job, **status("Формирование снимка"))
        with path.open("w", encoding="utf-8", newline="\n") as out:
            out.write(
                json.dumps(dict(registry=meta, region=region, version=VERSION), ensure_ascii=False)
                + "\n"
            )
            async for group in self.store.grouped(job["id"]):
                data = consolidate(group)
                counts["price_discrepancies"] += int("price_conflicts" in data)
                counts["retail_prices"] += int(bool(data["retail"]))
                counts["gold_prices"] += int(bool(data["gold"]))
                counts["product_rows"] += 1
                out.write(json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n")
        if counts["product_rows"] != counts["unique_codes"]:
            raise SourceFormatError("Не совпало число кодов в снимке и на страницах")
        report = status("Неполный обход" if failures else "Обход завершён")
        return SourcePriceList(
            None,
            Rows(path, config),
            [],
            dict(report, file_format="jsonl", registry=meta, network=dict(network.report)),
            [],
            VERSION,
        )
