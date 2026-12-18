# app/infrastructure/sources/petrovich.py
"""Каталог СТД «Петрович». Единственный источник сведений — списки из реестра."""

import asyncio
import hashlib
import json
import re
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
from playwright.async_api import async_playwright

from app.application.source_ports import SourceAccessError, SourceFormatError, SourcePriceList
from app.domain.xlsx_profile import normalize_unit
from app.infrastructure.sources.browser import _FLAGS
from app.infrastructure.sources.http import PinnedTransport, retry_delay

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
                or ident in seen
                or url != SITE + f"catalog/{ident}/"
            ):
                raise SourceFormatError("Неверная или повторная категория Петровича")
            seen.add(ident)
            branch = (*parents, name)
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
    if href := following.get(number + 1):
        url = urljoin(category.url, href)
        if page_number(category, url) != number + 1:
            raise SourceFormatError("Ссылка пропускает страницу")
        return url
    more = doc.xpath(".//*[@data-test='products-next-button']")
    if any(
        "disabled" not in b.attrib and b.get("aria-disabled") != "true" and "hidden" not in b.attrib
        for b in more
    ):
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
    """Блокировка или неверный регион запрещают дальнейшие переходы всех вкладок."""


class Network:
    def __init__(self, timeout):
        self.timeout = timeout
        self.slots = asyncio.Semaphore(14)
        self.navigation = {}
        self.stopped = None
        self.report = Counter()
        self.documents = []
        self.failures = {}

    def request(self, url, method, headers, body, remaining=2):
        # Один запрос без автоматического следования Location. IP проверяет общий транспорт.
        with httpx.Client(
            transport=PinnedTransport(), timeout=self.timeout, trust_env=False
        ) as client:
            with client.stream(method, url, headers=headers, content=body) as response:
                status = response.status_code
                if status in (401, 403, 429):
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
                if code in (403, 429) or (code == 401 and typ == "document"):
                    address = self.navigation.get(page, SITE)
                    reason = (
                        f"Петрович · HTTP {code} · {typ} · {urlsplit(req.url).hostname} · {address}"
                    )
                    # Одна вкладка останавливает весь обход, включая выдачу следующей категории.
                    self.stopped = Stop(
                        reason,
                        code,
                        temporary=False,
                        retry_after=retry_delay(fields.get("retry-after")),
                    )
                    return await route.abort()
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


@asynccontextmanager
async def tabs(grid, network):
    """Используем существующий изолированный Grid. CDP сам не продлевает сессию WebDriver."""
    url = grid.rstrip("/")
    caps = {"browserName": "chrome", "goog:chromeOptions": {"args": _FLAGS}}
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
                )
                context = await browser.new_context(
                    service_workers="block", accept_downloads=False, locale="ru-RU"
                )
                try:
                    await context.route("**/*", network.route)
                    pages = [await context.new_page() for _ in range(3)]
                    yield pages
                finally:
                    await context.close()
                    await browser.close()
        finally:
            pulse.cancel()
            with suppress(asyncio.CancelledError):
                await pulse
            with suppress(httpx.HTTPError):
                await client.delete(f"/session/{ident}", timeout=4)


_OBSERVE = """([root, fallback, selector, final]) => {
    const visible = el => el && el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
    const find = (base, q) => Array.from(base.querySelectorAll(q)).filter(visible);
    const list = document.querySelector(root) || document.querySelector(fallback);
    const cards = list ? Array.from(list.querySelectorAll(selector)) : [];
    const captcha = find(document, '[data-test="captcha"],iframe[src*="captcha"],#captcha,form[action*="captcha"]').length > 0
        || /captcha|подтвердите,? что вы (не робот|человек)|проверка безопасности|доступ ограничен/i.test(document.title)
        || (!cards.length && /введите код с картинки|вы не робот|подтвердите,? что вы человек/i.test(document.body?.innerText || ''));
    if (!final) {
        if (cards.length) cards[cards.length - 1].scrollIntoView({block:'end'});
        return {captcha, count:cards.length};
    }
    const header = document.querySelector('header') || document;
    const cities = find(header, '[data-test*="city"], [data-test*="region"], [data-test*="location"], [class*="city-name"],[class*="city-select"]')
        .map(n => n.innerText?.trim()).filter(t=>t && t.length <= 100);
    const pages = document.querySelector('#catalog-pagination');
    const area = document.querySelector('main') || document.body;
    return {captcha, cities,
        busy:!!list && (list.getAttribute('aria-busy')==='true' || list.matches('.ptui_loadable-content--loading_true,.ptui_loadable-content--loading')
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
    """Ровно три потребителя. Следующую категорию получает первая освободившаяся вкладка."""

    def __init__(self, network, region, save, limit=None):
        self.network = network
        self.region = region
        self.save = save
        self.limit = limit

    async def open(self, page, category, number, target, previous):
        network = self.network
        if network.stopped:
            raise network.stopped
        timeout = network.timeout * 1000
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
            if not response or response.status != 200:
                status = response.status if response else None
                if status in (401, 403, 429):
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
        actual = page_number(category, page.url)
        if actual != number and not (target == "button" and actual < number):
            raise SourceFormatError("Изменился адрес категории")
        return extract(data, category, number, self.region, previous)

    async def collect(self, page, category, history):
        previous = set()
        resume = 1
        target = category.url
        start = 1
        for saved in history:
            previous.update(saved["codes"])
            resume = saved["number"] + 1
            if saved["next"] != "button":
                target = saved["next"]
                start = resume
        # Если сайт даёт только кнопку, восстанавливаем DOM от последнего реального href.
        for number in range(start, 100001):
            if self.network.stopped:
                raise self.network.stopped
            for attempt in range(3):
                try:
                    state, following, items = await self.open(
                        page, category, number, target, previous if number >= resume else set()
                    )
                    break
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
                        or isinstance(error, SourceAccessError)
                        and not error.temporary
                    ):
                        raise SourceFormatError(
                            "Не удалось открыть страницу"
                            if isinstance(error, BrowserError)
                            else str(error)
                        ) from None
                    await asyncio.sleep(2**attempt)
            if number >= resume:
                codes = [p["code"] for p in items]
                stamp = datetime.now(UTC).isoformat()
                for p in items:
                    p.update(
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
                )
                await self.save(category.external_id, entry, items)
                history.append(entry)
                previous.update(codes)
            if not following:
                if number < resume:
                    raise SourceFormatError("Исчезла кнопка продолжения")
                return
            if self.limit and number >= self.limit:
                return
            target = following
        raise SourceFormatError("Превышено число страниц категории")

    async def run(self, pages, categories, checkpoints):
        remaining = iter(categories)

        async def slot(page):
            for category in remaining:
                history = checkpoints.setdefault(category.external_id, [])
                if history and not history[-1]["next"]:
                    continue
                try:
                    await self.collect(page, category, history)
                except Stop as exc:
                    self.network.stopped = exc
                    raise
                except SourceFormatError as exc:
                    if self.network.stopped:
                        raise self.network.stopped from None
                    await self.save(
                        category.external_id,
                        dict(
                            number=len(history) + 1,
                            state="error",
                            next=None,
                            codes=[],
                            url=category.url,
                            error=str(exc),
                        ),
                        [],
                    )

        tasks = [asyncio.create_task(slot(page)) for page in pages]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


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
        seen = set()
        counts = Counter(categories=len(categories), failed_categories=0)
        failures = []

        def record(entry):
            if entry["state"] == "error":
                counts["failed_categories"] += 1
                failures.append(
                    {"url": entry["url"], "page": entry["number"], "error": entry["error"]}
                )
            else:
                counts["pages"] += 1
                counts["duplicates"] += len(entry["codes"]) + len(seen)
                seen.update(entry["codes"])
                counts["duplicates"] -= len(seen)
                counts["unique_codes"] = len(seen)
            if not entry["next"]:
                counts["completed"] += 1
                counts[entry["state"] + "_categories"] += 1

        for history in checkpoints.values():
            for entry in history:
                record(entry)

        def status(stage):
            return dict(
                counts,
                stage=stage,
                region=region,
                incomplete=bool(failures),
                failures=failures[:12],
                elapsed_seconds=int((datetime.now(UTC) - job["started_at"]).total_seconds()),
            )

        lock = asyncio.Lock()

        async def save(key, entry, items):
            async with lock:
                record(entry)
                await self.store.save(job, key, entry, items, status("Сбор страниц каталога"))

        await progress(job, **status("Открытие каталога"))
        network = Network(self.timeout)
        if counts["completed"] < len(categories):
            try:
                async with tabs(self.grid, network) as pages:
                    await Crawl(network, region, save).run(pages, categories, checkpoints)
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
