# app/infrastructure/sources/petrovich_json.py
"""Сверка публичного JSON с результатом инструментов. В IPC уходят только поля каталога."""

import re
from decimal import Decimal, InvalidOperation

from app.application.source_ports import SourceFormatError

MOSCOW = "https://moscow.petrovich.ru/"
QUERY = "труба профильная 40х20х2"
CONTROL_CODES = ("603758", "603759")
CONTRACT = "petrovich-mcp-3.0.1-1"
SCOPE = "control"
LIMIT = 3
PARTIAL = "Контрольные карточки MCP. Перечисление разделов не подтверждено"


def require(condition, reason: str) -> None:
    if not condition:
        raise SourceFormatError(reason)


def code(value) -> str:
    require(bool(re.fullmatch(r"[1-9][0-9]{0,17}", str(value))), "Неверный код Петровича")
    return str(value)


def region(data: dict) -> None:
    require(isinstance(data, dict), "Ожидался объект каталога")
    for field in ("city_code", "region_code"):
        if field in data:
            require(data[field] == "msk", "Регион JSON отличается от Москвы")


def payload(body: dict, result: dict, tool: str) -> dict:
    region(body)
    state = body.get("state")
    require(isinstance(state, dict) and state.get("code") == 20001, "Не подтверждён state.code")
    meta = result.get("meta")
    require(
        isinstance(meta, dict) and meta.get("source") == tool and meta.get("cached") is False,
        "Нет свежего результата MCP",
    )
    data = body.get("data")
    region(data)
    return data


def search(body: dict, result: dict) -> dict:
    data = payload(body, result, "petrovich_search")
    rows = data.get("products")
    items = result.get("items")
    require(
        isinstance(rows, list)
        and isinstance(items, list)
        and 0 < len(rows) == len(items) == result.get("returned") <= LIMIT
        and result.get("query") == QUERY
        and result.get("page") == 1
        and result.get("sort") == "relevance",
        "Не подтверждена контрольная выдача MCP",
    )
    found = []
    for raw, item in zip(rows, items, strict=True):
        region(raw)
        ident = code(raw.get("code"))
        require(
            isinstance(item, dict) and item.get("product_id") == ident, "Расхождение кодов поиска"
        )
        found.append(ident)
    return dict(found=found, total=result.get("total_available"))


def price(raw: dict, result: dict) -> str | None:
    prices = raw.get("price")
    require(prices is None or isinstance(prices, dict), "Повреждён блок цены")
    for source in (raw, prices or {}):
        for key in ("currency", "currency_code"):
            require(source.get(key, "RUB") in ("RUB", "RUR", "руб.", "₽"), "Валюта не RUB")
    if raw.get("is_active") is False or raw.get("is_can_buy") is False:
        require(
            result.get("in_stock") is False and result.get("price_rub") is None,
            "Цена недоступного товара",
        )
        return None
    require(
        isinstance(result.get("in_stock"), bool) or result.get("in_stock") is None,
        "Неверный признак доступности",
    )
    amount = (prices or {}).get("retail")
    require(not isinstance(amount, bool) and "price_rub" in result, "Повреждена розничная цена")
    try:
        value = Decimal(str(amount if amount not in (None, "") else 0).replace(",", "."))
        require(value.is_finite() and 0 <= value < 10**14, "Некорректная розничная цена")
        if not value:
            require(result["price_rub"] is None, "Нет подтверждения розницы в JSON")
            return None
        require(
            result["in_stock"] is not False
            and value == Decimal(str(result["price_rub"]))
            and value == value.quantize(Decimal("0.01")),
            "Расхождение price_rub и price.retail",
        )
    except InvalidOperation as exc:
        raise SourceFormatError("Не удалось разобрать price.retail") from exc
    return f"{value:.2f}"


def properties(raw, specs, clean):
    """Сохраняем также повторения, исходную единицу и хвост за лимитом коннектора."""
    require(
        isinstance(raw, list) and isinstance(specs, list), "Не подтверждён список характеристик"
    )
    pairs, flat, identity = [], [], {}
    skipped = 0
    for prop in raw:
        require(isinstance(prop, dict), "Неверная структура свойства")
        name, unit = clean(prop.get("title")), clean(prop.get("unit"))
        values = prop.get("value")
        values = values if isinstance(values, list) else [values]
        parts = []
        for field in values:
            if isinstance(field, dict):
                require("title" in field, "Нет текста значения свойства")
                field = field["title"]
            require(
                field is None or isinstance(field, (str, int, float)), "Неизвестный тип значения"
            )
            if text := clean(field):
                parts.append(text)
            else:
                skipped += 1
        if not parts:
            skipped += int(not values)
            continue
        require(name, "Нет названия свойства")
        joined = ", ".join(parts)
        display = f"{joined} {unit}" if unit and not joined.endswith(unit) else joined
        flat.append(dict(label=name, value=display))
        for value in parts:
            pairs.append(dict(name=name, value=value, unit=unit or None, raw=display))
        slug = str(prop.get("slug") or "").lower()
        if slug == "brend" or name.lower() == "бренд":
            identity.setdefault("brand", set()).add(joined)
        if slug == "artikul" or name.lower() in ("артикул", "артикул производителя", "mpn"):
            identity.setdefault("article", set()).add(joined)
    require(specs == flat[:80], "Характеристики MCP расходятся с properties")
    require(all(len(v) == 1 for v in identity.values()), "Противоречивые бренд или артикул")
    return pairs, {k: next(iter(v)) for k, v in identity.items()}, skipped, len(flat) - len(specs)


def card(body: dict, result: dict, requested: str, clean) -> dict:
    raw = payload(body, result, "petrovich_card").get("product")
    region(raw)
    ident = code(raw.get("code"))
    require(ident == requested == result.get("product_id"), "Код ответа не совпал с запросом")
    url = MOSCOW + f"product/{ident}/"
    require(result.get("url") == url, "Несовпадение ссылки товара")
    title, unit = clean(raw.get("title")), clean(raw.get("unit_title"))
    require(title and title == result.get("title"), "Несовпадение названия")
    require(unit and unit == result.get("unit"), "Несовпадение основной единицы")
    specs = result.get("specs")
    params, identity, skipped, extra = properties(raw.get("properties"), specs, clean)
    brand = identity.get("brand")
    article = identity.get("article")
    require(not result.get("brand") or result["brand"] == brand, "Несовпадение бренда")
    # MCP при отсутствии артикула подставляет модель. Этот fallback не доказывает MPN.
    if article and result.get("mpn"):
        require(article == result["mpn"], "Несовпадение артикула")
    trail = raw.get("breadcrumbs") or []
    require(isinstance(trail, list), "Неизвестная структура пути")
    links = []
    for step in trail:
        require(isinstance(step, dict), "Ошибочный узел пути")
        if label := clean(step.get("title")):
            links.append(
                {
                    "id": code(step["code"]) if step.get("code") not in (0, "0", None) else None,
                    "name": label,
                }
            )
    path = [step["name"] for step in links]
    require(path == result.get("category_path"), "Путь категории отличается от MCP")
    category = next((step["id"] for step in reversed(links) if step["id"]), None)
    return dict(
        code=ident,
        name=title,
        url=url,
        unit_label=unit,
        price_quantity="1",
        region="Москва",
        city_code="msk",
        category=category,
        category_path=path,
        category_url=MOSCOW + f"catalog/{category}/" if category else None,
        breadcrumbs=links,
        page=1,
        brand=brand,
        article=article,
        mpn=article if article and article == result.get("mpn") and article != ident else None,
        availability=result.get("in_stock"),
        supply_on_order=result.get("supply_on_order"),
        supply_days=result.get("supply_days"),
        retail=price(raw, result),
        param=params,
        specs=specs,
        empty_values=skipped,
        extra_specs=extra,
        origin=dict(
            transport=CONTRACT,
            tool="petrovich_card",
            status=200,
            state=20001,
            cached=False,
            price_field="price_rub",
            unit_field="unit_title",
        ),
    )
