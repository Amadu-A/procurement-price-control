# app/infrastructure/seller_pages.py
"""Разбор конкретной публичной карточки. В соседних товарах и сниппетах цены не ищем."""

import json
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from lxml import html

from app.domain.specification_quantities import unit

AMOUNT = r"\d{1,12}(?:[ \u00a0]\d{3})*(?:[.,]\d{1,4})?"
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
DROP = r"analogs?|products-slider|goods.slider|products-slide|strikethrough|recommend|related|carousel|similar|accessories|recently|cross.sell|other.goods|upsell|marketing|adv-banner|also.buy|viewed|old.price|price.old|basket.items|product.list|catalog.list|reviews|comment"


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
        + r"|по карт[еы]|персональн\w* цен|по промокоду|за регистрацию|при покупке|акци[яи]|по запросу|для зарегистрирован",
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


def _evidence(main, name, seller, domain, properties, lines, tariffs):
    """Фрагменты одной карточки. Заголовки таблиц остаются при строках исполнений."""
    blocks = {"name": name}
    if seller != domain:
        blocks["seller"] = seller
    for i, t in enumerate(tariffs):
        if t.get("raw"):
            blocks[f"offer{i}"] = json.dumps(t["raw"], ensure_ascii=False)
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
                r"руб|₽|упаков|минимальн|артикул|кратност|продавец|наличи|цен[ау]|НДС|заказ от",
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


def parse(body, url, checked):
    tree = html.fromstring(body)
    domain = urlsplit(url).hostname.removeprefix("www.")
    markup = list(objects(tree))
    products = [o for o in markup if "Product" in as_list(o.get("@type"))]
    removed = []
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
            or re.search(DROP, name, re.I)
        ):
            node.drop_tree()
    headings = [clean(n.text_content()) for n in tree.xpath("//h1") if clean(n.text_content())]
    listing = not products and any("ItemList" in as_list(o.get("@type")) for o in markup)
    conflicts = []
    scopes = tree.xpath(
        '//*[contains(@itemtype,"/Product") and not(contains(@itemtype,"ProductGroup"))]'
    )
    if len(products) > 1 or len(scopes) > 1 or len(set(headings)) > 1:
        conflicts.append("Не выделена одна модификация")
    raw = products[0] if len(products) == 1 else {}
    main = (scopes or tree.xpath("//main") or [tree])[0]
    name = label(raw.get("name")) or next(iter(headings), "") or get_field(main, "name")
    if not name or not (products or scopes or headings):
        conflicts.append("Нет наименования модификации")
    stores = {
        label(o)
        for o in markup
        if any(kind in ("Store", "OnlineStore") for kind in as_list(o.get("@type"))) and label(o)
    }
    seller = (stores.pop() if len(stores) == 1 else "") or get_field(tree, "og:site_name") or domain
    sku = clean(raw.get("sku")) or get_field(main, "sku")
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
    for node in main.xpath('.//tr[.//*[@itemprop="price"] or .//*[contains(@class,"price")]]')[:10]:
        line = clean(" ".join(node.itertext()))
        if len(line) < 250:
            lines.append(line)
    for node in main.xpath(
        './/*[not(self::option) and (contains(@class,"price") or contains(@class,"stock") or @itemprop="offers" or contains(@class,"availability") or contains(@class,"buy"))]'
    )[:80]:
        line = clean(" ".join(node.itertext()))
        if line and len(line) < 320 and line not in lines:
            lines.append(line)
    region = get_field(main, "areaServed") or get_field(tree, "price:region")
    if not region:
        for x in tree.xpath('//*[contains(@class,"current-city") or @data-current-city]')[:2]:
            if 1 < len(v := clean(x.get("data-current-city") or x.text_content())) < 64:
                region = v
    offers = as_list(raw.get("offers"))
    micro = get_field(main, "price") or get_field(tree, "product:price:amount")
    code = get_field(main, "priceCurrency") or get_field(tree, "product:price:currency")
    if len(headings) == 1 and not any(_money(lines)):
        for node in main.xpath(".//p|.//div[not(div)]|.//td")[:80]:
            line = clean(" ".join(node.itertext()))
            if len(line) < 180 and line not in lines and re.search(r"цена|₽|руб", line, re.I):
                lines.append(line)
    visible = list(_money(lines))
    if (
        not products
        and not scopes
        and len(main.xpath('.//a[contains(@href,"product") or @itemprop="url"]')) > 1
    ):
        listing = True
    if listing:
        conflicts.append("Страница списка без однозначного исполнения")
    text = " · ".join(
        [
            *lines,
            *[
                p["quote"]
                for p in properties
                if re.search(UNIT_LABEL + r"|упаковк|кратность", p["name"], re.I)
            ],
        ]
    )[:1400]
    if not offers and (micro or visible):
        offers = [
            dict(
                price=micro or visible[0][0],
                priceCurrency=code,
                availability=get_field(main, "availability"),
                unitText=get_field(main, "unitText"),
            )
        ]
    tariffs = []
    for i, offer in enumerate(offers[:10]):
        if not isinstance(offer, dict):
            continue
        t = terms(text, offer)
        if vendor := label(offer.get("seller")):
            t["seller"] = vendor
            if len(offers) == 1:
                seller = vendor
        if data := label(offer.get("areaServed")):
            t["region"] = data
        t.update(
            fragment="Offer-" + str(i),
            raw={
                k: clean(offer[k])
                for k in (
                    "price",
                    "priceCurrency",
                    "availability",
                    "unitText",
                    "unitCode",
                    "priceValidUntil",
                    "priceSpecification",
                )
                if k in offer
            },
        )
        if offer.get("priceValidUntil") and str(offer["priceValidUntil"])[:10] < checked[:10]:
            t["restriction"] = "Срок действия цены истёк"
        if len(offers) > 1 and not (offer.get("priceSpecification") or offer.get("unitCode")):
            t["restriction"] = "Несколько тарифов без привязки к модификации"
        tariffs.append(t)
    amounts = {t["amount"] for t in tariffs} | {p for p, _ in visible}
    if micro:
        amounts.add(decimal_text(micro))
    if len(amounts - {None}) > 1 and len(offers) <= 1:
        conflicts.append("Значения цены расходятся")
    quoted_units = {_unit(m[2]) for m in re.finditer(BASIS, text, re.I)}
    if len(tariffs) == 1 and not conflicts:
        t = tariffs[0]
        units = {
            _unit(p["value"])
            for p in properties
            if re.fullmatch(UNIT_LABEL, p["name"].rstrip(": "), re.I)
            and re.fullmatch(UNIT_VALUE, p["value"], re.I)
        }
        if form_unit := _quantity_unit(main, t["amount"]):
            units.add(form_unit)
        quoted_units.update(units)
        if not t["unit"] and len(units) == 1:
            t["unit"] = next(iter(units))
            t["unit_source"] = "quantity" if form_unit else "property"
    tariff_units = {t["unit"] for t in tariffs if t.get("unit")}
    if len(offers) <= 1 and len(quoted_units | tariff_units) > 1:
        conflicts.append("Единицы цены расходятся")
    bases = {decimal_text(m[1] or "1") for m in re.finditer(BASIS, text, re.I)}
    if len(offers) <= 1 and len(bases | {t["basis"] for t in tariffs}) > 1:
        conflicts.append("Количество в базе цены расходится")
    return dict(
        domain=domain,
        url=url,
        checked_at=checked,
        name=name,
        manufacturer=label(raw.get("manufacturer")),
        brand=label(raw.get("brand")) or get_field(main, "brand"),
        sku=sku,
        mpn=mpn,
        properties=properties[:60],
        blocks=_evidence(main, name, seller, domain, properties, lines, tariffs),
        seller=seller,
        region=region or None,
        conflicts=conflicts,
        tariffs=tariffs,
        removed=removed[:4],
        visible=visible[:8],
        fragments=list(dict.fromkeys(lines))[:10],
        rows=_price_rows(main),
        listing=listing,
    )
