# scripts/petrovich_archive.py
"""Локальная сверка архивов формата petrovich-list-2. Нет подключения к сети и к БД."""

import asyncio
import re
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import urljoin

from lxml import html
from playwright.async_api import Error as BrowserError
from playwright.async_api import TimeoutError as BrowserTimeout

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.domain.xlsx_profile import normalize_unit
from app.infrastructure.sources.petrovich import (
    KEY as KEY,
)
from app.infrastructure.sources.petrovich import (
    MOSCOW,
    Stop,
    moscow_category,
)
from app.infrastructure.sources.petrovich import (
    REGISTRY as REGISTRY,
)
from app.infrastructure.sources.petrovich import (
    SITE as SITE,
)
from app.infrastructure.sources.petrovich import (
    Category as Category,
)
from app.infrastructure.sources.petrovich import (
    Network as Network,
)
from app.infrastructure.sources.petrovich import (
    consolidate as consolidate,
)
from app.infrastructure.sources.petrovich import (
    profile as profile,
)
from app.infrastructure.sources.petrovich import (
    registry as registry,
)
from app.infrastructure.sources.petrovich import (
    row as row,
)

VERSION = "petrovich-list-2"
ROOT = "#product-list-content"
CONTENT = ROOT + " > div.ptui_loadable-content.ptui_loadable-content--part_root.catalog-loader"
CARD = '[data-test="catalog-listing-item"][data-item-code]'
NEXT = '#catalog-pagination [data-test="products-next-button"]'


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


class NavigationError(SourceFormatError):
    """Исчерпаны попытки при временной недоступности страницы."""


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


class JournalReader:
    """Чтение сохранённых страниц без сокета и рабочего браузера."""

    def is_closed(self):
        return False


class Crawl:
    """Проверка последовательности, сумм и повторов по архивному журналу."""

    coverage = "registry"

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
        if isinstance(page, JournalReader):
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
        raise SourceFormatError("Требуется архив страниц")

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
