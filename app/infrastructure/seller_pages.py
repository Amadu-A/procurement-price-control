# app/infrastructure/seller_pages.py
"""Разбор конкретной публичной карточки. В соседних товарах и сниппетах цены не ищем."""

import json
import re
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from urllib.parse import urljoin, urlsplit

from lxml import html

from app.domain.seller_evidence import bind_tariffs, payment_terms
from app.domain.specification_quantities import unit

AMOUNT = r"(?:\d{1,3}(?:[ \u00a0]\d{3})+|\d{1,12})(?:[.,]\d{1,4})?"
RUB = r"(?:₽|руб(?:\.|лей)?|RUB|р\.)"
BASIS = r"(?:за|/)\s*(?:(\d+)\s*)?(шт(?:ук[ауи]?)?\.?|метр(?:а|ов)?|пог\.?\s*м|м|кг|упак(?:овк[ау])?\.?|уп\.?|бухт[ау]|рулон)(?!\w)"
CODES = {
    "C62": "шт.",
    "H87": "шт.",
    "PCE": "шт.",
    "MTR": "м",
    "KGM": "кг",
    "PK": "упак.",
    "EA": "шт.",
}
DROP = r"analogs?|products-slider|goods.slider|products-slide|strikethrough|recommend|related|carousel|similar|accessor|recently|cross.sell|other.goods|upsell|marketing|adv-banner|also.buy|viewed|old.?price|price.?old|basket.items|product.list|catalog.list|reviews|comment|delivery|shipping|previous.price|original.price|price.before"


def clean(x):
    return " ".join(str(x or "").split()).strip()[:500]


def decimal_text(x):
    try:
        v = Decimal(clean(x).replace(" ", "").replace(",", "."))
        if v.is_finite() and 0 < v < 10**13 and v == v.quantize(Decimal("0.000001")):
            return format(v.normalize(), "f")
    except InvalidOperation:
        pass
    return None


def label(x):
    return clean(x.get("name") if isinstance(x, dict) else x) if not isinstance(x, list) else ""


def get_field(element, key):
    nodes = element.xpath(".//*[@itemprop=$k or @property=$k or @name=$k]", k=key)
    values = {clean(n.get("content") or n.get("href") or n.text_content()) for n in nodes}
    return values.pop() if len(values) == 1 else ""


def as_list(obj):
    return obj if isinstance(obj, list) else [obj] if obj else []


def objects(tree):
    for code in tree.xpath('//script[@type="application/ld+json"]/text()')[:24]:
        try:
            values = json.loads(code)
        except (ValueError, RecursionError):
            continue
        for obj in as_list(values):
            if isinstance(obj, dict):
                for v in [obj, *as_list(obj.get("@graph")), *as_list(obj.get("mainEntity"))]:
                    if isinstance(v, dict):
                        yield v


def prop(name, value, u=None, source="table"):
    return dict(
        name=clean(name),
        value=clean(value),
        unit=clean(u) or None,
        fragment=source,
        quote=clean(f"{name} {value} {u or ''}"),
    )


def _unit(text):
    return {"упак": "упак.", "упаковку": "упак.", "бухту": "бухта", "штуку": "шт."}.get(
        text.lower(), CODES.get(text, unit(text))
    )


UNIT_LABEL = r"(?:единиц[аы] измерения|ед\.?\s*изм(?:ерения)?\.?)"
UNIT_VALUE = r"(?:шт\.?|штук[аи]?|кг|м|метр|упак\.?|упаковка|бухта|рулон)"


def _unit_properties(main):
    """Отдельная подпись свойства и его значение в одной строке списка."""
    for item in main.xpath(".//li[count(*)=2]|.//div[contains(@class,'prop') and count(*)=2]")[
        :500
    ]:
        left, right = item.xpath("./*")
        name, value = clean(left.text_content()), clean(right.text_content())
        if re.fullmatch(UNIT_LABEL, name.rstrip(": "), re.I) and re.fullmatch(
            UNIT_VALUE, value, re.I
        ):
            yield prop(name, value, source="property")


def _quantity_unit(main, amount):
    """Только явная единица у поля количества в форме с той же единственной ценой."""
    fields = main.xpath('.//form//input[@name="quantity" and @type="number"]')
    if len(fields) != 1 or not amount:
        return None
    field = fields[0]
    if field.get("step") != "1" or field.get("min", "1") != "1":
        return None
    sibling = field.xpath("following-sibling::*[1]")
    if not sibling or not re.fullmatch(UNIT_VALUE, value := clean(sibling[0].text_content()), re.I):
        return None
    form = field.xpath("ancestor::form[1]")[0]
    prices = [
        clean(" ".join(n.itertext()))
        for n in form.xpath('.//*[@itemprop="price" or contains(@class,"price")]')
    ]
    if {price for price, _ in _money(prices)} == {amount}:
        return _unit(value)
    return None


def terms(text, raw):
    """Тариф по явной цене и единице, неизвестные сведения остаются пустыми."""
    spec = raw.get("priceSpecification")
    spec = spec if isinstance(spec, dict) else {}
    qty = spec.get("referenceQuantity") or raw.get("referenceQuantity") or {}
    qty = qty if isinstance(qty, dict) else {}
    u = clean(
        qty.get("unitText")
        or qty.get("unitCode")
        or spec.get("unitCode")
        or raw.get("unitCode")
        or raw.get("unitText")
    )
    basis = decimal_text(qty.get("value") or 1)
    if m := re.search(BASIS, text, re.I):
        if not u:
            u = m[2]
        if not qty:
            basis = decimal_text(m[1] or "1")
    if not u and (m := re.search(RUB + r"\s+(шт\.?|м|кг|упак\.?)(?![а-я])", text, re.I)):
        u = m[1]
    if not u and (m := re.search(UNIT_LABEL + r"\s*[:—-]?\s*([а-я.]+)", text, re.I)):
        u = m[1]
    u = _unit(u)
    price = decimal_text(raw.get("price") or spec.get("price"))
    money = clean(raw.get("priceCurrency") or spec.get("priceCurrency")).upper()
    if not money and re.search(r"\d\s*" + RUB, text, re.I):
        money = "RUB"
    stock = clean(raw.get("availability")).split("/")[-1].lower()
    availability = None
    if stock in {"instock", "limitedavailability"} or re.search(r"\bв наличии\b", text, re.I):
        availability = "available"
    if stock in {"outofstock", "discontinued", "preorder", "soldout"} or re.search(
        r"нет в наличии|под заказ|снят с производства|нет на складе|отсутствует", text, re.I
    ):
        availability = "unavailable"
    if availability == "available" and re.search(r"уточнит[ье] наличие", text, re.I):
        availability = None
    restriction = None
    if re.search(r"для (?:физлиц|юрлиц|юридических лиц)|после (?:входа|регистрации)", text, re.I):
        restriction = "Требуется подтверждение условий тарифа"
    if re.search(
        r"(?:^|\s)от\s*"
        + AMOUNT
        + r"\s*"
        + RUB
        + r"|по карт[еы]|клубн|с картой|со скидкой|персональн\w* цен|по промокоду|за регистрацию|при покупке|акци[яи]|по запросу|для зарегистрирован",
        text,
        re.I,
    ):
        restriction = "Условная цена, цена от или по запросу"
    if spec.get("priceType") or raw.get("@type") == "AggregateOffer":
        restriction = "Агрегированная или специальная цена"
    if re.search("оптов|опт\\b", text, re.I) and not re.search(r"от \d+ шт", text, re.I):
        restriction = "Не подтверждено условие оптовой цены"
    if re.search(AMOUNT + r"\s*(?:[-…–—]|\.{2,}|до)\s*" + AMOUNT + r"\s*" + RUB, text, re.I):
        restriction = "Указан диапазон цен"
    if re.search(r"по (?:запросу|звонку)|цена договорная", text, re.I):
        restriction = "Цена по запросу"
    mode = "unknown"
    if spec.get("valueAddedTaxIncluded") is True or re.search(
        r"с ндс|включая ндс|ндс включ[её]н|в т\.?\s*ч\.? ндс", text, re.I
    ):
        mode = "included"
    if spec.get("valueAddedTaxIncluded") is False or re.search("без ндс", text, re.I):
        mode = "excluded"
    result = dict(
        amount=price,
        unit=u or None,
        basis=basis,
        currency=money or None,
        vat_mode=mode,
        availability=availability,
        restriction=restriction,
        quote=text[:640],
        delivery=None,
    )
    for k, pattern in (
        ("minimum", r"минимальн\w* (?:заказ|партия|количество)\s*[:—-]?\s*(\d+)"),
        ("increment", r"кратност\w*(?: заказа)?\s*[:—-]?\s*(\d+)"),
        ("tier", r"от\s+(\d+)\s*шт"),
        ("stock", r"(?:в наличии|остаток)\s*[:—-]?\s*(\d+)\s*шт"),
        ("vat_rate", r"ндс\s+(\d{1,2})\s*%"),
    ):
        if m := re.search(pattern, text, re.I):
            result[k] = decimal_text(m[1])
    if m := re.search(
        r"(?:в упаковке|упаковк[ау]|бухт[ау]|рулон|упак\.?)\s*[:(]?\s*(\d+(?:[.,]\d+)?)\s*(шт|м|кг)\b",
        text,
        re.I,
    ):
        result["pack"] = dict(quantity=decimal_text(m[1]), unit=unit(m[2]))
    if m := re.search(r"доставка[^.;]{1,60}", text, re.I):
        result["delivery"] = m[0]
    return result


def _money(lines):
    for line in lines:
        for m in re.finditer(r"(?<![\d.,])(" + AMOUNT + r")\s*" + RUB + r"(?!\w)", line, re.I):
            if amount := decimal_text(m[1]):
                yield amount, line


def search_price(value: str | None, *, snippet=False) -> dict:
    """Предварительная цена выдачи. При нескольких суммах не выбираем одну из них."""
    text = " ".join((value or "").split())[:12000]
    matches = list(_money([text]))
    if not matches and not snippet and re.fullmatch(AMOUNT, text):
        return dict(price=decimal_text(text), evidence=text)
    distinct = {amount for amount, _ in matches}
    if len(distinct) != 1:
        return dict(price=None, evidence=None if snippet else text or None)
    match = re.search(r"(?<![\d.,])(" + AMOUNT + r")\s*" + RUB + r"(?!\w)", text, re.I)
    fragment = text[max(0, match.start() - 26) : match.end() + 42]
    t = terms(fragment, {"price": matches[0][0]})
    return dict(
        price=t["amount"],
        currency="RUB",
        unit=t["unit"],
        evidence=fragment,
        price_kind=t.get("restriction"),
        search_basis=t["basis"],
    )


def _price_rows(main):
    """Тарифы таблицы адресуем полным обозначением строки, не общей шапкой."""
    rows = []
    for tr in main.xpath(".//tr")[:150]:
        cells = [clean(" ".join(cell.itertext())) for cell in tr.xpath("./td|./th")]
        if len(cells) < 2:
            continue
        line = " ".join(cells)
        if len(line) > 620:
            continue
        prices = list(_money([line]))
        names = [
            cell
            for cell in cells
            if len(cell) > 5
            and re.search(r"\w{3}", cell)
            and re.search(r"\d", cell)
            and not re.search(RUB, cell, re.I)
        ]
        if len(prices) == 1 and len(names) == 1:
            rows.append(dict(name=names[0], tariff=terms(line, {"price": prices[0][0]})))
    return rows


def _evidence(main, name, seller, domain, properties, lines):
    """Фрагменты одной карточки. Заголовки таблиц остаются при строках исполнений."""
    blocks = {"name": name}
    if seller != domain:
        blocks["seller"] = seller
    for i, p in enumerate(properties[:60]):
        blocks[f"property{i}"] = p["quote"]
    for i, line in enumerate(lines):
        blocks[f"price{i}"] = line
    seen = set(blocks.values())
    for i, tr in enumerate(main.xpath(".//tr[td]")[:500]):
        row = clean(" ".join(tr.itertext()))
        if row in seen or not re.search(r"\d", row):
            continue
        header = tr.xpath("ancestor::table[1]//tr[th][1]")
        prefix = clean(" ".join(header[0].itertext()))[:180] if header else ""
        blocks[f"row{i}"] = f"{prefix} | {row}" if prefix else row
        seen.add(row)
    for i, node in enumerate(
        main.xpath(".//p|.//div[not(div)]|.//li[not(ul)]|.//label|.//dd")[:1600]
    ):
        line = clean(" ".join(node.itertext()))
        if (
            len(line) > 360
            or line in seen
            or not re.search(
                r"руб|₽|упаков|минимальн|артикул|кратност|продавец|наличи|цен[ау]|НДС|заказ от|безналичн",
                line,
                re.I,
            )
        ):
            continue
        blocks[f"body{i}"] = line
        seen.add(line)
        if len(seen) > 650:
            break
    return {k: v for k, v in blocks.items() if v}


def _page_error(tree, listing, name, product, rows):
    """Заголовок раздела или текст ошибки не подтверждают наличие товара."""
    header = clean(" ".join(tree.xpath("//title/text()") + [name]))
    if re.search(
        r"captcha|капча|подтвердите,? что вы|проверка браузера|вы не робот|just a moment",
        header,
        re.I,
    ):
        return "Сайт требует дополнительной проверки"
    if re.search(
        r"ошибка (?:403|404|50\d)|access denied|доступ (?:закрыт|ограничен|запрещ[её]н)|(?:страница|товар) не найден|page not found|^404\b|сайт (?:на реконструкции|в разработке)",
        header,
        re.I,
    ):
        return "Страница недоступна или товар не найден"
    if listing or (
        not rows
        and len(tree.xpath('//*[@itemtype and contains(@itemtype, "/ItemList")]'))
        and not product
    ):
        return "Страница списка без однозначного исполнения"
    if not product and not rows:
        if re.search(
            r"инструкци[яи]|документаци[яи]|руководство|стать[яи]|паспорт изделия|результаты поиска",
            header,
            re.I,
        ):
            return "Документ или раздел сайта вместо товара"
        return "Нет признаков конкретной карточки товара"
    return None


def _selected(main):
    """Учитываем выбор модификации на странице, а не первый элемент списка."""
    chosen = main.xpath(
        './/*[@aria-selected="true" or @aria-checked="true" or @selected or @checked or @data-selected="true" or @data-active="true" or contains(concat(" ", normalize-space(@class), " "), " selected ") or contains(concat(" ", normalize-space(@class), " "), " active ")]'
    )[:60]
    ids, variants, units = set(), set(), set()
    for node in chosen:
        if code := clean(node.get("data-sku")):
            ids.add(code)
        name = clean(node.get("data-variant") or node.get("title") or " ".join(node.itertext()))
        if re.fullmatch(UNIT_VALUE, name, re.I):
            units.add(_unit(name))
        elif (
            name
            and not any(_money([name]))
            and len(name) <= 120
            and (
                node.get("data-sku")
                or node.get("data-variant")
                or re.search(
                    "variant|modif|option|size|sku",
                    node.get("class", "") + node.getparent().get("class", ""),
                    re.I,
                )
            )
        ):
            variants.add(name)
    return tuple(next(iter(s)) if len(s) == 1 else "" for s in (ids, variants, units))


def _one_product(products, sku, headings):
    if len(products) <= 1:
        return products
    for matches in (
        [p for p in products if sku and clean(p.get("sku")) == sku],
        [p for p in products if label(p.get("name")) in headings],
    ):
        if len(matches) == 1:
            return matches
    return products


def _price_parts(line):
    """Разбиваем только явные границы подписей, сохраняя неизвестность прочих условий."""
    if len(list(_money([line]))) < 2:
        parts = [line]
    else:
        parts = re.split(
            r"\s*[·|;]\s*(?=[^·|;]*(?:₽|руб|RUB|р\.))|(?<=\s)(?=(?:розниц|опт|по карте|клубн|доставка|старая цена).*\d\s*(?:₽|руб|RUB|р\.))",
            line,
            flags=re.I,
        )
    for part in parts:
        if not re.search(
            r"доставк|итого|сумма заказа|старая цена|экономия|стоимость услуг", part, re.I
        ):
            yield part.strip()


def _visible(main, sku, lines, url):
    """Цена и её подпись берутся из ближайшего собственного блока покупки."""
    nodes = main.xpath(
        './/tr|.//*[not(self::option) and (@itemprop="price" or @itemprop="offers" or contains(@class,"price") or contains(@class,"buy") or contains(@class,"club") or contains(@class,"wholesale") or contains(@class,"retail") or contains(@class,"tariff"))]'
    )[:200]
    if not any(_money([clean(" ".join(n.itertext())) for n in nodes])):
        nodes += main.xpath(".//p|.//div[not(div)]|.//td")[:80]
    covered = set()
    seen = set()
    for node in nodes:
        if node in covered:
            continue
        # Ссылки на другие варианты комплектации могут находиться внутри блока покупки.
        links = node.xpath("ancestor-or-self::a[@href]|.//a[@href]")
        if any(
            not link.get("href").startswith("#")
            and urljoin(url, link.get("href")).split("#")[0] != url.split("#")[0]
            and any(_money([clean(" ".join(link.itertext()))]))
            for link in links[:40]
        ):
            continue
        line = clean(" ".join(node.itertext()))
        if not line or len(line) > 400 or not any(_money([line])):
            continue
        children = [
            clean(" ".join(child.itertext()))
            for child in node.xpath('.//*[@itemprop="price" or contains(@class,"price")]')[:60]
        ]
        amounts = {p for p, _ in _money([line])}
        child_amounts = {p for p, _ in _money(children)}
        if child_amounts and (len(list(_money([line]))) > 1 or amounts != child_amounts):
            continue
        scope = node.xpath("ancestor-or-self::*[@data-sku or @data-variant][1]")
        owner = scope[0] if scope else node
        code = clean(owner.get("data-sku"))
        if sku and code and sku != code:
            continue
        variant = clean(owner.get("data-variant"))
        parent = node.getparent()
        if (
            parent is not None
            and parent.tag not in ("main", "body", "html", "table", "tbody", "form")
            and node.tag != "tr"
        ):
            context = clean(" ".join(parent.itertext()))
            if (
                len(context) < 240
                and len(amounts) == 1
                and [p for p, _ in _money([context])] == list(amounts)
                and not parent.xpath(".//h1")
            ):
                node, line = parent, context
        covered.update(node.iterdescendants())
        for part in _price_parts(line):
            matches = list(_money([part]))
            if not matches:
                continue
            k = (part, code, variant)
            if k in seen:
                continue
            seen.add(k)
            lines.append(part)
            for amount, _ in matches:
                yield amount, part, code, variant, f"price{len(lines) - 1}"


def _unique_visible(visible):
    """Дубли адаптивной вёрстки без самостоятельных условий или другого исполнения."""
    for item in visible:
        amount, line, code, variant, _ = item
        peers = [
            other[1]
            for other in visible
            if other[0] == amount and other[2:4] == (code, variant) and other != item
        ]
        if any(line in other for other in peers) and (
            re.fullmatch(AMOUNT + r"\s*" + RUB, line, re.I)
            or any(
                other.startswith(line + " - ") or other.startswith(line + " Для ")
                for other in peers
            )
        ):
            continue
        yield item


def _label(t):
    for pattern, label in (
        (r"клубн|по карте|с картой", "По карте"),
        (r"опт|от\s+\d+\s*шт", "Оптовая"),
        (r"розни", "Розничная"),
        (r"юридических лиц|юрлиц", "Для юридических лиц"),
        (r"акци[яи]|скидк|промокод", "Акционная"),
    ):
        if re.search(pattern, t["quote"], re.I):
            t["special"] = label != "Розничная" and bool(t.get("restriction"))
            return label
    return "Цена на странице" if not t.get("raw") else "Предложение продавца"


def _tariffs(offers, visible, blocks, checked, shared, sku, variant):
    """Дополняем предложение разметки только из совпадающей видимой цены."""
    pending = list(visible)
    options = []
    for i, offer in enumerate(offers[:16]):
        if not isinstance(offer, dict):
            continue
        target = offer.get("itemOffered") or {}
        if not isinstance(target, dict):
            target = {}
        code = clean(offer.get("sku") or target.get("sku"))
        if code and sku and code != sku:
            continue
        t = terms("", offer)
        if not t["amount"]:
            continue
        own = clean(offer.get("name"))
        match = [
            v for v in visible if v[0] == t["amount"] and (not code or not v[2] or code == v[2])
        ]
        text = own
        evidence = [f"offer{i}"]
        tied_variant = ""
        if len(match) == 1:
            item = match[0]
            tied_variant = item[3]
            text = " ".join((own, item[1])).strip()
            evidence.append(item[-1])
            if item in pending:
                pending.remove(item)
            visible_terms = terms(item[1], {})
            if any(
                t.get(k) not in (None, "unknown")
                and visible_terms.get(k) not in (None, "unknown")
                and t[k] != visible_terms[k]
                for k in ("currency", "unit", "vat_mode")
            ) or (
                t["basis"] != "1" and visible_terms["unit"] and t["basis"] != visible_terms["basis"]
            ):
                pending.append(item)
        t = terms(" · ".join(filter(None, [text, shared])), offer)
        if vendor := label(offer.get("seller")):
            t["seller"] = vendor
        if region := label(offer.get("areaServed")):
            t["region"] = region
        if offer.get("priceValidUntil") and str(offer["priceValidUntil"])[:10] < checked[:10]:
            t["restriction"] = "Срок действия цены истёк"
        raw = {
            k: clean(offer[k])
            for k in (
                "name",
                "itemOffered",
                "sku",
                "price",
                "priceCurrency",
                "availability",
                "unitText",
                "unitCode",
                "priceValidUntil",
                "priceSpecification",
                "referenceQuantity",
                "areaServed",
                "seller",
            )
            if k in offer
        }
        blocks[evidence[0]] = json.dumps(raw, ensure_ascii=False)
        t.update(
            raw=raw,
            sku=code or sku,
            variant=label(target.get("name")) or tied_variant or variant,
            evidence_ids=evidence,
        )
        options.append(t)
    for amount, line, code, label_text, ref in pending:
        t = terms(" · ".join(filter(None, [line, shared])), {"price": amount})
        if len(list(_money([line]))) > 1:
            t["restriction"] = "Несколько сумм без отдельных подписей"
        t.update(sku=code or sku, variant=label_text or variant, evidence_ids=[ref])
        options.append(t)
    for i, t in enumerate(options):
        t.update(id=f"t{i}", fragment=t["evidence_ids"][0], label=_label(t))
        t["evidence_ids"] += [
            k for k in ("name", "sku", "variant", "terms", "region", "active_unit") if k in blocks
        ]
        if t["variant"] or t["sku"]:
            key = f"binding{i}"
            blocks[key] = " · ".join(filter(None, [t["sku"], t["variant"]]))
            t["evidence_ids"].append(key)
    return options


def parse(body, url, checked):
    tree = html.fromstring(body)
    domain = urlsplit(url).hostname.removeprefix("www.")
    category = bool(
        tree.xpath('//h1[contains(@class,"catalog-products")]')
        and len(tree.xpath('//a[contains(@class,"product-card") and @href]')) > 1
    )
    removed = []
    for node in tree.xpath(
        '//*[@class or @aria-selected="false" or @data-selected="false" or @data-active="false"]'
    ):
        if re.search(DROP, node.get("class", ""), re.I) or any(
            node.get(k) == "false" for k in ("aria-selected", "data-selected", "data-active")
        ):
            if re.search(r"old.?price|price.?old|strikethrough", node.get("class", ""), re.I):
                removed.append(clean(node.text_content()))
            node.drop_tree()
    markup = list(objects(tree))
    products = [o for o in markup if "Product" in as_list(o.get("@type"))]
    for node in tree.xpath(
        '//del|//s|//strike|//script|//iframe|//style|//footer|//header|//nav|//noscript|//aside|//form[@role="search"]|//*[@class or @hidden or @style or @aria-hidden or @type="hidden"]'
    ):
        name = node.get("class", "")
        if node.tag in {"del", "s", "strike"} or re.search(r"old.price|price.old", name, re.I):
            removed.append(clean(node.text_content()))
        if (
            node.tag
            in {
                "del",
                "s",
                "strike",
                "script",
                "iframe",
                "style",
                "footer",
                "header",
                "nav",
                "noscript",
                "aside",
            }
            or node.get("hidden") is not None
            or node.get("aria-hidden") == "true"
            or node.get("type") == "hidden"
            or re.search(
                r"display\s*:\s*none|visibility\s*:\s*hidden|line-through",
                node.get("style", ""),
                re.I,
            )
        ):
            node.drop_tree()
    headings = [clean(n.text_content()) for n in tree.xpath("//h1") if clean(n.text_content())]
    listing = not products and any("ItemList" in as_list(o.get("@type")) for o in markup)
    if not products and (
        category or len(tree.xpath('//a[contains(@class,"post_title") and @href]')) > 1
    ):
        listing = True
    conflicts = []
    scopes = tree.xpath(
        '//*[contains(@itemtype,"/Product") and not(contains(@itemtype,"ProductGroup"))]'
    )
    main = (scopes or tree.xpath("//main") or [tree])[0]
    selected, variant, active_unit = _selected(main)
    products = _one_product(products, selected or get_field(main, "sku"), headings)
    if len(products) > 1 or len(scopes) > 1 or len(set(headings)) > 1:
        conflicts.append("Не выделена одна модификация")
    raw = products[0] if len(products) == 1 else {}
    name = label(raw.get("name")) or next(iter(headings), "") or get_field(main, "name")
    if not name or not (products or scopes or headings):
        conflicts.append("Нет наименования модификации")
    stores = {
        label(o)
        for o in markup
        if any(kind in ("Store", "OnlineStore") for kind in as_list(o.get("@type"))) and label(o)
    }
    seller = (stores.pop() if len(stores) == 1 else "") or get_field(tree, "og:site_name") or domain
    sku = selected or clean(raw.get("sku")) or get_field(main, "sku")
    if selected and raw.get("sku") and selected != clean(raw["sku"]):
        conflicts.append("Выбранный SKU расходится с данными товара")
    # Не оставляем суммы соседних вариантов в резервных фрагментах для модели.
    for node in main.xpath(".//*[@data-sku or @data-variant]"):
        code = clean(node.get("data-sku"))
        execution = clean(node.get("data-variant"))
        if (sku and code and sku != code) or (
            variant and execution and variant.casefold() != execution.casefold()
        ):
            node.drop_tree()
    mpn = clean(raw.get("mpn")) or get_field(main, "mpn")
    properties = []
    for pair in as_list(raw.get("additionalProperty")):
        if isinstance(pair, dict) and pair.get("name") and pair.get("value"):
            properties.append(
                prop(
                    pair["name"], pair["value"], pair.get("unitText"), "Product.additionalProperty"
                )
            )
    for tr in main.xpath(".//tr|.//dl")[:100]:
        cells = [clean(c.text_content()) for c in tr.xpath("./td|./th|./dt|./dd")]
        if len(cells) == 2 and len(cells[0]) < 76 and len(cells[1]) < 145:
            if re.fullmatch("артикул производителя|mpn", cells[0], re.I):
                mpn = mpn or cells[1]
            if re.fullmatch("код товара|артикул|sku", cells[0], re.I):
                sku = sku or cells[1]
            properties.append(prop(*cells))
    properties.extend(_unit_properties(main))
    lines = []
    raw_visible = list(_visible(main, sku, lines, url))
    visible = list(_unique_visible(raw_visible[:16]))
    region = get_field(main, "areaServed") or get_field(tree, "price:region")
    if not region:
        for x in tree.xpath('//*[contains(@class,"current-city") or @data-current-city]')[:2]:
            if 1 < len(v := clean(x.get("data-current-city") or x.text_content())) < 64:
                region = v
    offers = as_list(raw.get("offers"))
    micro = decimal_text(get_field(main, "price") or get_field(tree, "product:price:amount"))
    code = get_field(main, "priceCurrency") or get_field(tree, "product:price:currency")
    if micro and not any(
        isinstance(o, dict) and decimal_text(o.get("price")) == micro for o in offers
    ):
        offers = [
            *offers,
            dict(
                price=micro,
                priceCurrency=code,
                availability=get_field(main, "availability"),
                unitText=get_field(main, "unitText"),
            ),
        ]
    rows = _price_rows(main)
    if (
        not products
        and not scopes
        and not rows
        and (
            len(main.xpath('.//a[contains(@href,"product") or @itemprop="url"]')) > 1
            or len(
                main.xpath(
                    './/*[contains(@class,"product-card") or contains(@class,"catalog-item") or contains(concat(" ", normalize-space(@class), " "), " product-item ")][.//a]'
                )
            )
            > 1
            or main.xpath('.//h1[contains(@class,"catalog-products")]')
        )
    ):
        listing = True
    if listing:
        conflicts.append("Страница списка без однозначного исполнения")
    if len(raw_visible) > 16 or len(offers) > 16:
        conflicts.append("Слишком много тарифов для однозначного выбора")
    blocks = _evidence(main, name, seller, domain, properties, lines[:16])
    common = [
        p["quote"]
        for p in properties
        if re.search(UNIT_LABEL + r"|упаковк|кратность", p["name"], re.I)
    ]
    for node in main.xpath(
        './/*[contains(@class,"stock") or contains(@class,"availability") or contains(@class,"minimum") or contains(@class,"pack") or self::p or self::li or (self::div and not(div) and (contains(.,"инимальн") or contains(.,"ратност")))]'
    )[:200]:
        line = clean(" ".join(node.itertext()))
        if (
            len(line) < 220
            and not any(_money([line]))
            and re.search(
                r"в наличии|под заказ|наличие|кратность|минимальн|упаковк|включая НДС|без НДС",
                line,
                re.I,
            )
        ):
            common.append(line)
    shared = " · ".join(dict.fromkeys(common))[:640]
    blocks.update(
        {
            k: v
            for k, v in dict(
                sku=sku, variant=variant, terms=shared, region=region, active_unit=active_unit
            ).items()
            if v
        }
    )
    tariffs = _tariffs(offers, visible[:16], blocks, checked, shared, sku, variant)
    if len(tariffs) == 1:
        t = tariffs[0]
        if t.get("seller"):
            seller = t["seller"]
        units = {
            _unit(p["value"])
            for p in properties
            if re.fullmatch(UNIT_LABEL, p["name"].rstrip(": "), re.I)
            and re.fullmatch(UNIT_VALUE, p["value"], re.I)
        }
        if form_unit := _quantity_unit(main, t["amount"]):
            units.add(form_unit)
            blocks["quantity_unit"] = form_unit
            t["evidence_ids"].append("quantity_unit")
        if active_unit:
            units.add(active_unit)
        if t.get("unit"):
            units.add(t["unit"])
        units.update(_unit(m[2]) for m in re.finditer(BASIS, t["quote"], re.I))
        if len(units) > 1:
            conflicts.append("Единицы цены расходятся")
        elif not t["unit"] and units:
            t["unit"] = units.pop()
            t["unit_source"] = "quantity" if form_unit else "property"
        bases = {decimal_text(m[1] or "1") for m in re.finditer(BASIS, t["quote"], re.I)}
        if len(bases | {t["basis"]}) > 1:
            conflicts.append("Количество в базе цены расходится")
    product = bool(
        name
        and (
            products
            or scopes
            or sku
            or mpn
            or tariffs
            or properties
            or main.xpath(
                './/*[@itemprop="offers" or contains(@class,"buy") or contains(@class,"price")]'
            )
        )
    )
    return bind_tariffs(
        dict(
            domain=domain,
            url=url,
            checked_at=checked,
            name=name,
            snapshot=sha256(body.encode() if isinstance(body, str) else body).hexdigest(),
            manufacturer=label(raw.get("manufacturer")),
            brand=label(raw.get("brand")) or get_field(main, "brand"),
            sku=sku,
            mpn=mpn,
            variant=variant,
            properties=properties[:60],
            blocks=blocks,
            seller=seller,
            region=region or None,
            conflicts=conflicts,
            tariffs=tariffs,
            removed=removed[:4],
            visible=[(amount, line) for amount, line, *_ in visible[:16]],
            fragments=lines[:16],
            rows=rows,
            listing=listing,
            non_product=_page_error(tree, listing, name, product, rows),
            **payment_terms(blocks),
        )
    )


def reparse_cached(card: dict) -> dict:
    """Снимок без исходного DOM не устраняет прежний конфликт, но показывает все суммы."""
    if card.get("snapshot") or card.get("tariff_options") or card.get("error"):
        return card
    blocks = dict(card.get("blocks", {}))
    result = dict(card, blocks=blocks, **payment_terms(blocks))
    if "Значения цены расходятся" not in card.get("conflicts", []):
        return result
    options = []
    for _, line in card.get("visible", []):
        for part in _price_parts(line):
            for amount, _ in _money([part]):
                if any(t["amount"] == amount and t["quote"] == part for t in options):
                    continue
                t = terms(part, {"price": amount})
                ref = f"saved{len(options)}"
                blocks[ref] = part
                t.update(
                    id=ref,
                    evidence_ids=[ref],
                    label=_label(t),
                    variant=card.get("variant"),
                    sku=card.get("sku"),
                )
                options.append(t)
    for t in card.get("tariffs", []):
        if t.get("amount") and all(t["amount"] != v["amount"] for v in options):
            options.append(
                dict(t, id=f"saved{len(options)}", evidence_ids=[], label="Сохранённая цена")
            )
    if options:
        result.update(
            tariff_options=options,
            tariff_decision=dict(
                status="ambiguous",
                tariff_id=None,
                evidence_ids=[],
                alternatives=[t["id"] for t in options],
                reason="Неполный снимок, назначение цен не подтверждено",
            ),
        )
    return result
