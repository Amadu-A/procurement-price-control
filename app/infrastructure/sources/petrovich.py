# app/infrastructure/sources/petrovich.py
"""Каталог СТД «Петрович». Единственный источник сведений — списки из реестра."""

import asyncio
import hashlib
import json
import logging
import re
from collections import Counter
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
from pathlib import Path
from time import monotonic
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

from lxml import html
from playwright.async_api import Error as BrowserError
from playwright.async_api import TimeoutError as BrowserTimeout

from app.application.source_ports import SourceAccessError, SourceFormatError, SourcePriceList
from app.domain.xlsx_profile import normalize_unit

logger = logging.getLogger(__name__)
SITE = "https://petrovich.ru/"
KEY = "petrovich"
REGISTRY = Path("examples/petrovich_reestr.json")
VERSION = "petrovich-list-2"
MOSCOW = "https://moscow.petrovich.ru/"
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
        refresh_interval_hours=0,
        refresh_time="00:05",
        refresh_weekday=5,
        config=dict(
            parser=KEY,
            parser_version=VERSION,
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


_PRICE = (
    "@data-test='product-retail-price' or @data-test='product-gold-price' "
    "or @data-test='product-price' or @data-test='product-main-price'"
)
_CONDITIONAL = re.compile(
    r"\b(?:(?:по|с)\s+(?:(?:клубной|золотой|дисконтной)\s+)?карт(?:е|ой)"
    r"|(?:владельцев|держателей)\s+(?:(?:клубной|золотой|дисконтной)\s+)?карт(?:ы)?"
    r"|(?:только\s+)?для\s+(?:участников|членов)\s+клуба|клубная\s+цена"
    r"|по\s+промокоду|при\s+покупке\s+от\s+\d+|только\s+для\s+юрлиц)\b",
    re.I,
)
_ABSENT = re.compile(r"(?:нет в наличии|по запросу|снят с продажи|нет цены)", re.I)


def _hidden(el):
    """Учитываем и снимок отрисовки Chromium, и явные признаки в исходной разметке."""
    style = (el.get("style") or "").lower().replace(" ", "")
    return (
        "hidden" in el.attrib
        or "display:none" in style
        or "visibility:hidden" in style
        or el.get("aria-hidden") == "true"
        or el.get("data-ppc-hidden") == "true"
        or (
            el.get("data-tab-active") == "false"
            and (el.get("data-test") or "").endswith("-content")
        )
    )


def _discarded(el):
    return (
        el.tag in {"del", "s", "strike"}
        or "line-through" in (el.get("style") or "").lower()
        or el.get("data-test") in {"product-benefit", "product-old-price", "product-saving"}
        or any(
            el.get(key) == "true"
            for key in (
                "data-line-through",
                "data-line-through-only-digits",
                "data-ppc-struck",
            )
        )
    )


def _caption(block, card):
    """Вторая цена может иметь собственные условия. Читаем подпись только этой группы."""
    group = block
    for parent in block.iterancestors():
        if parent is card or len(parent.xpath(f".//*[{_PRICE}]")) > 1:
            break
        group = parent
        if "--part_priceBlock" in (group.get("class") or ""):
            break

    def labels(el):
        if _hidden(el) or _discarded(el) or el.tag in {"script", "style"}:
            return
        yield from (el.text or "", el.get("aria-label", ""), el.get("title", ""))
        for child in el:
            yield from labels(child)
            yield child.tail or ""

    parts = list(labels(group))
    previous = group.getprevious()
    if previous is not None and not previous.xpath(f"descendant-or-self::*[{_PRICE}]"):
        if previous.tag in {"label", "span", "small", "div"} or "label" in (
            previous.get("data-test") or ""
        ):
            parts.extend(labels(previous))
    return clean(" ".join(parts))


def _prominence(span, block):
    """Размер и насыщенность в браузере. Для сохранённого HTML есть типографика сайта."""
    size = span.get("data-ppc-font-size") or block.get("data-ppc-font-size")
    if size and re.fullmatch(r"\d+(\.\d+)?", size):
        weight = span.get("data-ppc-weight") or block.get("data-ppc-weight", "400")
        return Decimal(size), int(weight) if weight.isdecimal() else 400
    style = (span.get("style") or "") + ";" + (block.get("style") or "")
    explicit = re.search(r"font-size:\s*(\d+(?:\.\d+)?)px", style)
    classes = block.get("class") or ""
    level = re.search(r"common-h(\d+)", classes)
    bold = "bold" in classes or re.search(r"font-weight:\s*(bold|[6-9]00)", style)
    if explicit:
        return Decimal(explicit[1]), 700 if bold else 400
    return 10 - int(level[1]) if level else 0, 700 if bold else 400


def public_price(node):
    """Выбираем действующую публичную цену за выбранную единицу, без пересчёта выгоды."""
    candidates = {}
    absence = False
    blocks = node.xpath(f".//*[{_PRICE}][not(.//*[{_PRICE}])]")
    for block in blocks:
        if any(_hidden(el) for el in (block, *block.iterancestors())):
            continue
        if any(_discarded(el) for el in (block, *block.iterancestors())) or _CONDITIONAL.search(
            _caption(block, node)
        ):
            absence = True
            continue
        spans = block.xpath(
            ".//*[contains(concat(' ',normalize-space(@class),' '),' price-r__text ')]"
        )
        if not spans:
            if clean(block.text_content()) in ("—", "-", "Нет цены", "По запросу"):
                absence = True
                continue
            if len(block):
                raise SourceFormatError("Изменилась разметка цены")
            spans = [block]
        for span in spans:
            if any(_hidden(el) for el in (span, *span.iterancestors())):
                continue
            if any(_discarded(el) for el in (span, *span.iterancestors())) or span.xpath(
                ".//s|.//del|.//strike"
            ):
                absence = True
                continue
            raw = clean(span.text_content()).removesuffix("₽").strip()
            if raw in ("—", "-", "По запросу", "Нет цены"):
                absence = True
                continue
            if not re.fullmatch(r"(?:\d{1,15}|\d{1,3}(?: \d{3}){1,4})(?:[,.]\d{1,2})?", raw):
                raise SourceFormatError("Некорректная цена")
            amount = Decimal(raw.replace(" ", "").replace(",", "."))
            if amount:
                rank = _prominence(span, block)
                candidates.setdefault(rank, set()).add(amount)
            else:
                absence = True
    if not candidates:
        if (
            absence
            or node.xpath(".//*[@data-test='product-no-price' or @data-availability='unavailable']")
            or _ABSENT.search(node.text_content())
        ):
            return None
        raise SourceFormatError("Не подтверждено отсутствие цены")
    main = candidates[max(candidates)]
    if len(main) != 1:
        raise SourceFormatError("Невозможно определить основную цену")
    return format(main.pop(), ".2f")


def parameters(node):
    """Сохраняем исходную пару с единицей. Справочник обрабатывает её при публикации."""
    pairs = []
    for field in node.xpath(".//*[@data-test='product-description']/span"):
        label = field.text_content()
        previous = field.getprevious()
        if previous is not None and previous.tag != "br" and not clean(label).endswith(":"):
            continue
        name = clean(label).removesuffix(":").rstrip()
        value = field.tail or ""
        for sibling in field.itersiblings():
            if sibling.tag == "br" or (
                sibling.tag == "span" and clean(sibling.text_content()).endswith(":")
            ):
                break
            value += sibling.text_content() + (sibling.tail or "")
        if name and clean(value):
            pairs.append({"name": name, "value": clean(value), "raw": label + value})
    return pairs


_UNITS = {
    "штуку": "шт.",
    "штука": "шт.",
    "штук": "шт.",
    "метр": "м",
    "метра": "м",
    "метров": "м",
    "погонный метр": "м",
    "квадратный метр": "м²",
    "кв. м": "м²",
    "кв.м": "м²",
    "м2": "м²",
    "кубический метр": "м³",
    "куб. м": "м³",
    "куб.м": "м³",
    "м3": "м³",
    "упаковку": "упак.",
    "упаковка": "упак.",
    "уп.": "упак.",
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
    if units and len(selected) != 1:
        return label, None, None
    text = clean(selected[0].text_content()) if selected else label
    text = re.sub(r"^(?:цена\s+)?за\s*", "", text, flags=re.I).strip()
    if not text:
        return label, None, None
    match = re.fullmatch(r"(?:(\d{1,15}(?:[,.]\d{1,8})?)\s*)?(.+)", text)
    part = match[2].casefold()
    unit = _UNITS.get(part) or normalize_unit(part)
    quantity = (match[1] or "1").replace(",", ".")
    if unit not in {*_UNITS.values(), "м", "т", "л", "м²", "м³", "м.п.", "пог. м"} or not Decimal(
        quantity
    ):
        return "За " + text, None, None
    return "За " + text, unit, quantity


def product_url(node, code):
    links = node.xpath(".//*[@data-test='product-link']/@href") or node.xpath(
        ".//*[@data-test='product-title']/ancestor::a[1]/@href"
    )
    canonical = MOSCOW + f"product/{code}/"
    if not links:
        raise SourceFormatError(f"Нет ссылки на товар {code}")
    for raw in links:
        href = raw.split("?")[0].split("#")[0]
        if not re.fullmatch(rf"(?:{re.escape(MOSCOW)}|/?)product/{code}/?", href):
            raise SourceFormatError(f"Ссылка не соответствует коду {code}")
    return canonical


def item(node):
    code = node.get("data-item-code", "")
    printed = content(node, "product-code")
    name = content(node, "product-title")
    if not re.fullmatch(r"[0-9]+", code) or (printed and printed != code) or not name:
        raise SourceFormatError("В списке отсутствует название или не совпадает код товара")
    label, unit, quantity = sale_unit(node)
    availability = set(node.xpath(".//@data-availability"))
    return dict(
        code=code,
        name=name,
        url=product_url(node, code),
        param=parameters(node),
        unit=unit,
        unit_label=label,
        price_quantity=quantity,
        availability=(
            True
            if availability == {"available"}
            else False
            if availability == {"unavailable"}
            else None
        ),
        retail=public_price(node),
    )


def row(data, index, config):
    """Код магазина — ключ предложения. Артикул и MPN берём из отдельных полей."""
    params = {e["name"].casefold(): e["value"] for e in reversed(data["param"])}
    retail = data["retail"]
    terms = {
        "retail_only": True,
        "price_labels": {"listed_price": "Розничная цена"},
        "region": config["price_region"],
        "unit_label": data["unit_label"],
    }
    if not data["unit"]:
        terms["unconfirmed_price_unit"] = True
    article = params.get("артикул производителя") or params.get("артикул")
    pack = params.get("количество в упаковке", "")
    count = re.fullmatch(r"([1-9]\d{0,14})\s*(?:шт\.?|штук[аи]?)", pack, re.I)
    pack_quantity = None
    if count and data["unit"] in ("шт.", "упак."):
        pack_quantity = count[1]
        if data["unit"] == "шт.":
            terms["pack_informational"] = True
        else:
            terms["package_conversion"] = dict(unit="упак.", content_unit="шт.", quantity=count[1])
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
        pack_quantity=pack_quantity,
        currency="RUB",
        vat_mode="unknown",
        listed_price=retail,
        retail_price=retail,
        price_flags={"retail_price": "numeric" if retail else "missing"},
        is_available_in_source=data.get("availability") is not False,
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


def moscow_category(category):
    base = f"catalog/{category.external_id}/"
    if not category.external_id.isdecimal() or category.url not in (SITE + base, MOSCOW + base):
        raise SourceFormatError("Раздел не соответствует реестру")
    return replace(category, url=MOSCOW + base)


def supplier_retry(value: str | None, received: datetime) -> tuple[str, datetime | None]:
    """Срок от сайта считается один раз, в момент ответа. Задержка транспорта сюда не входит."""
    if value is None:
        return "absent", None
    value = value.strip(" \t")
    try:
        if value.isascii() and value.isdecimal():
            kind, until = "seconds", received + timedelta(seconds=int(value))
        # parsedate_to_datetime допускает произвольный хвост и неявный часовой пояс.
        # Принимаем три формы HTTP-date, в том числе устаревшие RFC 850 и asctime.
        elif re.fullmatch(
            r"(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), \d{2} [a-z]{3} \d{4}"
            r"|(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day, \d{2}-[a-z]{3}-\d{2})"
            r" \d{2}:\d{2}:\d{2} GMT"
            r"|(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) [a-z]{3} [ \d]\d \d{2}:\d{2}:\d{2} \d{4}",
            value,
            re.ASCII | re.IGNORECASE,
        ):
            kind, until = "date", parsedate_to_datetime(value).replace(tzinfo=UTC)
        else:
            return "invalid", None
        # Отсекаем переполнение при отображении сохранённого срока оператору.
        until.astimezone(ZoneInfo("Europe/Moscow"))
        return kind, until
    except (TypeError, ValueError, OverflowError):
        return "invalid", None


def response_details(response) -> dict:
    """До проверки DOM сохраняем только безопасные признаки ответа, в том числе для HTTP 200."""
    observed = datetime.now(UTC)
    headers = response.headers
    kind, until = supplier_retry(headers.get("retry-after"), observed)
    request_id = headers.get("x-request-id") or headers.get("x-correlation-id")
    return dict(
        observed_at=observed,
        retry_after_kind=kind,
        retry_at=until,
        response_id=hashlib.sha256(request_id.encode()).hexdigest()[:16] if request_id else None,
    )


class Stop(SourceAccessError):
    """Общий отказ. Остановить весь обход и сохранить последнюю контрольную точку."""

    def __init__(
        self,
        message: str,
        http_status: int | None = None,
        *,
        temporary: bool = False,
        retry_after: float | None = None,
        observed_at: datetime | None = None,
        retry_after_kind: str = "absent",
        retry_at: datetime | None = None,
        response_id: str | None = None,
        denied: bool = False,
    ) -> None:
        self.observed_at = observed_at or datetime.now(UTC)
        if retry_after is not None:
            retry_after_kind = "seconds"
            retry_at = self.observed_at + timedelta(seconds=retry_after)
        self.retry_after_kind = retry_after_kind
        self.retry_at = retry_at
        self.response_id = response_id
        self.denied = denied or http_status in (401, 403, 429)
        delay = max(0, (retry_at - self.observed_at).total_seconds()) if retry_at else 0
        super().__init__(message, http_status, temporary=temporary, retry_after=delay)

    @classmethod
    def from_response(cls, message: str, response) -> "Stop":
        return cls(message, response.status, **response_details(response))

    def details(self) -> dict:
        return dict(
            status=self.http_status,
            denied=self.denied,
            observed_at=self.observed_at.isoformat(),
            retry_after_kind=self.retry_after_kind,
            retry_at=self.retry_at.isoformat() if self.retry_at else None,
            response_id=self.response_id,
        )


class NavigationError(SourceFormatError):
    """Исчерпаны попытки при временной недоступности страницы."""


class Network:
    """Состояние одной сессии. Публичный каталог не требует входа в профиль."""

    def __init__(self, timeout):
        self.timeout = timeout
        self.navigation = {}
        self.failures = {}
        self.stopped = None
        self.report = Counter()
        self.owner = None
        self.main_status = None
        self.document = {}

    def page_denial(self, reason: str) -> Stop:
        return Stop(reason, self.main_status, denied=True, **self.document)


class BrowserChannel:
    """По UNIX-сокету передаются только команды каталога и результаты разбора."""

    def __init__(self, reader, writer, network):
        self.reader = reader
        self.writer = writer
        self.network = network
        self.url = ""

    def is_closed(self):
        return self.reader.at_eof() or self.writer.is_closing()

    async def request(self, **request):
        try:
            async with asyncio.timeout(self.network.timeout + 55):
                self.writer.write(json.dumps(request).encode() + b"\n")
                await self.writer.drain()
                length = int.from_bytes(await self.reader.readexactly(4))
                if not 0 < length <= 16_000_000:
                    raise Stop("Некорректный размер ответа браузера")
                result = json.loads(await self.reader.readexactly(length))
        except (OSError, EOFError, ValueError, TimeoutError) as exc:
            raise Stop("Потеряно соединение с браузером Петровича") from exc
        self.network.report.update(result.get("metrics", {}))
        if error := result.get("error"):
            if result.get("format"):
                raise SourceFormatError(error)
            if result.get("temporary"):
                raise SourceAccessError(error, result.get("status"), temporary=True)
            # У старой службы retry_after мог быть резервной секундой. Не переносим её.
            raise Stop(
                error,
                result.get("status"),
                observed_at=datetime.fromisoformat(result["observed_at"])
                if result.get("observed_at")
                else None,
                retry_after_kind=result.get("retry_after_kind", "absent"),
                retry_at=datetime.fromisoformat(result["retry_at"])
                if result.get("retry_at")
                else None,
                denied=result.get("denied", False),
                response_id=result.get("response_id"),
            )
        return result


@asynccontextmanager
async def tabs(browser, network):
    try:
        reader, writer = await asyncio.open_unix_connection(browser)
    except OSError as exc:
        raise Stop("Браузер Петровича недоступен") from exc
    try:
        page = BrowserChannel(reader, writer, network)
        await page.request(action="open", owner=network.owner, version=VERSION)
        yield [page]
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


_OBSERVE = r"""([root, fallback, selector, final]) => {
    const visible = el => el && el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
    const find = (base, q) => Array.from(base.querySelectorAll(q)).filter(visible);
    const list = document.querySelector(fallback) || document.querySelector(root);
    const loader = document.querySelector(root) || list;
    const cards = list ? Array.from(list.querySelectorAll(selector)) : [];
    const captcha = find(document, '[data-test="captcha"],iframe[src*="captcha"],#captcha,form[action*="captcha"]').length > 0
        || /captcha|подтвердите,? что вы (не робот|человек)/i.test(document.title)
        || (!cards.length && /введите код с картинки|вы не робот|подтвердите,? что вы человек/i.test(document.body?.innerText || ''));
    const refused = !cards.length && /в доступе отказано|доступ (временно )?(ограничен|запрещ[её]н)|access denied/i.test(document.title + ' ' + document.body?.innerText);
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
    // Оформление из CSS может отсутствовать в outerHTML. Метки ставим только на копии.
    const renderedCard = card => {
        const copy = card.cloneNode(true);
        const selector = '.price-r__text,[data-test="product-price"],[data-test="product-main-price"],[data-test="product-retail-price"],[data-test="product-gold-price"]';
        const targets = copy.querySelectorAll(selector);
        card.querySelectorAll(selector).forEach((price, i) => {
            const sample = targets[i], style = getComputedStyle(price);
            sample.dataset.ppcFontSize = String(parseFloat(style.fontSize));
            sample.dataset.ppcWeight = String(parseFloat(style.fontWeight));
            if (!visible(price) && style.display !== 'contents') sample.dataset.ppcHidden = 'true';
            for (let n = price; n && n !== card; n = n.parentElement) {
                const s = getComputedStyle(n);
                if (s.opacity === '0' || s.display === 'none') sample.dataset.ppcHidden = 'true';
                if (s.textDecorationLine.includes('line-through')) sample.dataset.ppcStruck = 'true';
            }
        });
        return copy.outerHTML;
    };
    return {captcha, cities, total,
        busy:!!loader && (loader.getAttribute('aria-busy')==='true' || loader.matches('.ptui_loadable-content--loading_true,.ptui_loadable-content--loading')
            || find(list,'[aria-busy="true"],[data-test="loader"],.ptui_loadable-content__loader,.ptui_spinner').length > 0),
        cards:cards.map(renderedCard),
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
            raise network.page_denial("Петрович · страница отказа в доступе")
        if data.get("captcha"):
            raise network.page_denial("Петрович · сайт запросил CAPTCHA")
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
    return ("mixed" if category.parent and data.get("children") else "products"), following, items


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
        if target != "button" and page_number(category, target) != number:
            raise SourceFormatError("Разрыв последовательности страниц")
        if isinstance(page, BrowserChannel):
            result = await page.request(
                action="page", category=category.external_id, number=number, target=target
            )
            page.url = result["url"]
            actual = page_number(category, page.url)
            if actual != number and not (target == "button" and actual < number):
                raise SourceFormatError("Изменился адрес категории")
            self.page_total = result["total"]
            rows = result["items"]
            if rows and {r["code"] for r in rows} <= previous:
                raise SourceFormatError("Повтор списка без продвижения")
            return result["state"], result["next"], rows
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
            if network.stopped:
                raise network.stopped
            if not response or response.status not in (200, 401):
                status = response.status if response else None
                if status in (403, 429, 503):
                    refusal = Stop.from_response(f"HTTP {status}", response)
                    if status != 503 or refusal.retry_at:
                        raise refusal
                raise SourceAccessError(f"Страница каталога · HTTP {status}", status)
        try:
            async with asyncio.timeout(network.timeout + 10):
                data = await observe(page, 10 if number == 1 else 6, network)
        except TimeoutError:
            raise SourceAccessError("Исчерпано время ожидания DOM", temporary=True) from None
        if network.stopped:
            raise network.stopped
        if response and response.status == 401 and network.main_status != 200:
            raise Stop.from_response("Петрович · HTTP 401 · проверка не открыла каталог", response)
        if network.main_status in (401, 403, 429):
            raise Stop(
                f"HTTP {network.main_status} · документ", network.main_status, temporary=False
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
                    category=category.external_id,
                    priced=[p["code"] for p in items if p["retail"] is not None],
                    next=following,
                    codes=codes,
                    observed_at=stamp,
                    url=page.url,
                    total=total,
                    end_reason=None
                    if following
                    else ("site_count" if total is not None else state if not items else "no_next"),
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
        for source_category in categories:
            category = moscow_category(source_category)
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
                    category=category.external_id,
                    observed_at=datetime.now(UTC).isoformat(),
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
    """Последнее наблюдение задаёт цену и единицу вместе. Разделы храним все."""
    ordered = sorted(records, key=lambda r: (r["observed_at"], r["category"], r["page"]))
    last = ordered[-1].copy()
    last["categories"] = list(dict.fromkeys(r["category"] for r in ordered))
    last["locations"] = [
        {k: r[k] for k in ("category_url", "page", "observed_at")} for r in ordered
    ]
    if len(ordered) > 1:
        params = {}
        for r in reversed(ordered):
            for fact in r["param"]:
                params.setdefault((fact["name"], fact["value"], fact.get("unit")), fact)
        last["param"] = list(params.values())
    prices = {(r["retail"], r["unit"], r["price_quantity"]) for r in ordered}
    if len(prices) > 1:
        last["price_conflicts"] = {
            "retail": [
                dict(
                    amount=r["retail"],
                    unit=r["unit"],
                    quantity=r["price_quantity"],
                    url=r["category_url"],
                    page=r["page"],
                    observed_at=r["observed_at"],
                )
                for r in ordered
            ]
        }
    return last


class Petrovich:
    def __init__(self, store, browser, timeout, region):
        self.region = region
        self.store, self.browser, self.timeout = store, browser, timeout

    async def cleanup(self):
        """Жизненным циклом Chromium владеет служба хоста. Разрыв сокета закрывает сессию."""
        return None

    async def register(self):
        if not REGISTRY.is_file():
            if await self.store.configured(KEY):
                raise SourceFormatError("В образе нет реестра подключённого каталога Петровича")
            return None
        meta, _ = registry()
        settings = profile(meta, self.region)
        return await self.store.register(KEY, "СТД «Петрович»", SITE, settings)

    async def snapshot(self, job, source, path, progress):
        meta, categories = registry()
        config = source["config"]
        region = config.get("price_region") or "Москва"
        if (
            region != "Москва"
            or config.get("parser_version") != VERSION
            or config["registry"]["sha256"] != meta["sha256"]
            or source["full_catalog"]
        ):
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
            retail_prices=0,
            missing_prices=0,
            duplicates=0,
        )
        failures = []
        current = {}
        without_counter = {}

        priced = set()

        def record(entry, earlier):
            if entry["state"] == "error":
                counts["failed_categories"] += 1
                if len(failures) < len(categories):
                    failures.append(
                        {
                            "category": entry["category"],
                            "url": entry["url"],
                            "page": entry["number"],
                            "error": entry["error"],
                        }
                    )
                return
            counts["pages"] += 1
            if entry["next"]:
                return
            counts["completed"] += 1
            if entry.get("total") is None:
                counts["without_total"] += 1
                if entry.get("category"):
                    without_counter[entry["category"]] = entry.get("end_reason", entry["state"])
            counts[entry["state"] + "_categories"] += 1
            # В публикацию и итоговое число кодов входят лишь полностью пройденные разделы.
            for mark in (*earlier, entry):
                counts["duplicates"] += len(mark["codes"]) + len(seen)
                seen.update(mark["codes"])
                priced.update(mark.get("priced", []))
                counts["duplicates"] -= len(seen)
            counts["unique_codes"] = len(seen)
            counts["retail_prices"] = len(priced)
            counts["missing_prices"] = len(seen) - len(priced)

        for history in checkpoints.values():
            if history:
                counts["pages"] += len(history) - 1
                record(history[-1], history[:-1])

        start = monotonic()
        already = counts["completed"]

        def status(stage):
            advanced = counts["completed"] - already
            return dict(
                counts,
                **current,
                stage=stage,
                region=region,
                estimated_seconds_left=int(
                    (monotonic() - start)
                    * (len(categories) - counts["completed"] - len(failures))
                    / advanced
                )
                if advanced
                else None,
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
                async with tabs(self.browser, network) as pages:
                    await Crawl(network, region, save, before=before).run(
                        pages, categories, checkpoints
                    )
            except Stop as exc:
                await self.store.blocked(job, exc, network.report)
                raise
            except BrowserError as exc:
                raise SourceAccessError("Прервано соединение с Chromium", temporary=True) from exc
        if not seen:
            raise SourceFormatError("Нет подтверждённых товаров. Предыдущий каталог сохранён")
        seen.clear()
        priced.clear()
        checkpoints.clear()
        await progress(job, **status("Формирование снимка"))
        counts["retail_prices"] = counts["missing_prices"] = 0
        with path.open("w", encoding="utf-8", newline="\n") as out:
            out.write(
                json.dumps(dict(registry=meta, region=region, version=VERSION), ensure_ascii=False)
                + "\n"
            )
            async for group in self.store.grouped(job["id"]):
                data = consolidate(group)
                counts["price_discrepancies"] += int("price_conflicts" in data)
                counts["retail_prices"] += int(bool(data["retail"]))
                counts["missing_prices"] += int(not data["retail"])
                counts["product_rows"] += 1
                out.write(json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n")
        if counts["product_rows"] != counts["unique_codes"]:
            raise SourceFormatError("Не совпало число кодов в снимке и на страницах")
        report = status("Неполный обход" if failures else "Обход завершён")
        report["categories_without_counter"] = without_counter
        return SourcePriceList(
            None,
            Rows(path, config),
            [],
            dict(report, file_format="jsonl", registry=meta, network=dict(network.report)),
            [],
            VERSION,
        )
