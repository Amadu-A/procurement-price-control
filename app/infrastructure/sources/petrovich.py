# app/infrastructure/sources/petrovich.py
"""Каталог СТД «Петрович». Один путь через MCP и общий механизм публикации."""

import asyncio
import hashlib
import json
import logging
import re
from collections import Counter
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from time import monotonic
from zoneinfo import ZoneInfo

from app.application.source_ports import SourceAccessError, SourceFormatError, SourcePriceList
from app.infrastructure.sources import petrovich_json as mcp

logger = logging.getLogger(__name__)
SITE = "https://petrovich.ru/"
KEY = "petrovich"
REGISTRY = Path("examples/petrovich_reestr.json")
VERSION = mcp.CONTRACT
MOSCOW = mcp.MOSCOW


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
    mpn = params.get("mpn") or params.get("артикул производителя")
    brand = params.get("бренд") or params.get("торговая марка")
    if data.get("origin", {}).get("transport") == VERSION:
        article, mpn, brand = data["article"], data["mpn"], data["brand"]
        if article == data["code"]:
            article = None
        terms.update(
            available=data["availability"],
            supply_days=data["supply_days"],
            supply_on_order=data["supply_on_order"],
        )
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
        mpn=mpn,
        brand=brand,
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
        opened = await page.request(action="open", owner=network.owner, version=VERSION)
        if opened.get("coverage") != mcp.SCOPE:
            raise Stop("Не подтверждён режим MCP")
        yield [page]
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


PLAN = "control-plan"


def control_codes(found):
    if not isinstance(found, list) or not 1 <= len(found) <= mcp.LIMIT:
        raise SourceFormatError("Нет подтверждённой выдачи поиска")
    return list(dict.fromkeys((*mcp.CONTROL_CODES, *map(mcp.code, found))))


def verified(item, ident, region):
    from app.domain.xlsx_profile import normalize_unit

    if (
        not isinstance(item, dict)
        or item.get("code") != ident
        or item.get("city_code") != "msk"
        or item.get("region") != region
        or item.get("url") != MOSCOW + f"product/{ident}/"
        or item.get("origin", {}).get("transport") != VERSION
        or not item.get("unit_label")
        or not isinstance(item.get("param"), list)
        or not isinstance(item.get("specs"), list)
    ):
        raise SourceFormatError("Не подтверждены код, регион или данные карточки")
    unit = item["unit_label"].strip().casefold()
    item["unit"] = {"м3": "м³", "уп.": "упак.", "пара": "пара"}.get(unit) or normalize_unit(unit)
    return item


class Crawl:
    """Частичная публикация. Пока нет подтверждённого перечисления по ID, считаем только контроль."""

    coverage = mcp.SCOPE

    def __init__(self, network, region, save, *, before):
        self.network, self.region = network, region
        self.save, self.before = save, before

    async def request(self, page, action, **params):
        for attempt in range(3):
            if self.network.stopped:
                raise self.network.stopped
            await self.before(action, params.get("code"))
            try:
                return await page.request(action=action, **params)
            except Stop:
                raise
            except SourceAccessError as error:
                if error.http_status in (401, 403, 406, 429) or not error.temporary or attempt == 2:
                    raise Stop(str(error), error.http_status) from error
                await asyncio.sleep(2 ** (attempt + 1))

    @staticmethod
    def validate(checkpoints):
        for entries in checkpoints.values():
            if (
                len(entries) != 1
                or entries[0].get("transport") != VERSION
                or entries[0].get("city_code") != "msk"
            ):
                raise SourceFormatError("Контрольная точка другого формата или региона")
        if not checkpoints:
            return []
        if not checkpoints.get(PLAN):
            raise SourceFormatError("Устарел контрольный список MCP. Начните новый обход")
        plan = checkpoints[PLAN][0]
        codes = control_codes(plan.get("found"))
        if plan.get("queue") != codes or set(checkpoints) - {PLAN, *("card-" + c for c in codes)}:
            raise SourceFormatError("Изменился контрольный список MCP")
        for key, entries in checkpoints.items():
            entry = entries[0]
            if key != entry.get("category") or entry.get("number") != 1 or entry.get("next"):
                raise SourceFormatError("Нарушена последовательность MCP")
            if key != PLAN and (
                entry.get("state") != "products"
                or entry.get("codes") != [key.removeprefix("card-")]
            ):
                raise SourceFormatError("Расхождение сохранённого кода карточки")
        return codes

    async def run(self, pages, categories, checkpoints):
        (page,) = pages
        codes = self.validate(checkpoints)
        if not codes:
            result = await self.request(page, "search")
            found = result.get("found")
            codes = control_codes(found)
            plan = dict(
                transport=VERSION,
                city_code="msk",
                number=1,
                category=PLAN,
                url=MOSCOW,
                state="children",
                next=None,
                observed_at=datetime.now(UTC).isoformat(),
                codes=[],
                found=found,
                queue=codes,
                search_total=result.get("total"),
            )
            await self.save(PLAN, plan, [])
            checkpoints[PLAN] = [plan]
        plan = checkpoints[PLAN][0]
        for ident in codes:
            key = "card-" + ident
            if checkpoints.get(key):
                continue
            entry = dict(
                transport=VERSION,
                city_code="msk",
                category=key,
                number=1,
                url=MOSCOW + f"product/{ident}/",
                next=None,
                codes=[],
            )
            try:
                result = await self.request(page, "card", code=ident, found=plan["found"])
                item = verified(result.get("item"), ident, self.region)
            except SourceFormatError as exc:
                entry.update(
                    state="error", observed_at=datetime.now(UTC).isoformat(), error=str(exc)
                )
                batch = []
            else:
                item["observed_at"] = datetime.now(UTC).isoformat()
                entry.update(
                    state="products",
                    codes=[ident],
                    observed_at=item["observed_at"],
                    priced=[ident] if item["retail"] is not None else [],
                    specs=len(item["specs"]),
                    pairs=len(item["param"]),
                    extra_specs=item.get("extra_specs", 0),
                    empty_values=item.get("empty_values", 0),
                )
                batch = [item]
            await self.save(key, entry, batch)
            checkpoints[key] = [entry]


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
        control = Crawl.coverage == mcp.SCOPE
        if control:
            Crawl.validate(checkpoints)
        counts = Counter(
            cards_requested=0,
            cards_saved=0,
            cards_failed=0,
            specs=0,
            pairs=0,
            no_specs=0,
            pending_cards=0,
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
            if control:
                if entry.get("transport") != VERSION or entry.get("city_code") != "msk":
                    raise SourceFormatError("Чужая контрольная точка")
                if entry["category"] == PLAN:
                    counts["pages"] += 1
                    counts["planned_cards"] = len(entry["queue"])
                    counts["duplicates"] = (
                        len(mcp.CONTROL_CODES) + len(entry["found"]) - len(entry["queue"])
                    )
                    return
                counts["cards_requested"] += 1
                if entry["state"] == "error":
                    counts["cards_failed"] += 1
                    failures.append(
                        dict(
                            category=entry["category"],
                            url=entry["url"],
                            page=1,
                            error=entry["error"],
                        )
                    )
                    return
                counts["cards_saved"] += 1
                counts["no_specs"] += int(not entry["specs"])
                for key in ("specs", "pairs", "extra_specs", "empty_values"):
                    counts[key] += entry[key]
                seen.update(entry["codes"])
                priced.update(entry["priced"])
                counts["unique_codes"] = len(seen)
                counts["retail_prices"] = len(priced)
                counts["missing_prices"] = len(seen) - len(priced)
                return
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
            if control:
                counts["pending_cards"] = counts["planned_cards"] - counts["cards_saved"]
                current.update(coverage=mcp.SCOPE, limitation=mcp.PARTIAL, transport=VERSION)
                if counts["cards_requested"] and counts["pending_cards"] and not failures:
                    current["eta_cards_seconds"] = int(
                        (monotonic() - start) * counts["pending_cards"] / counts["cards_requested"]
                    )
                else:
                    current.pop("eta_cards_seconds", None)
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
                incomplete=control or bool(failures),
                failures=failures,
                network=dict(network.report),
                elapsed_seconds=int((datetime.now(UTC) - job["started_at"]).total_seconds()),
            )

        async def before(category, number, target=None):
            if control:
                await self.store.heartbeat(job)
                current.update(current_code=number, current_page=1)
                await progress(
                    job,
                    **status(
                        "Контрольный поиск MCP"
                        if category == "search"
                        else f"Карточка MCP · {number}"
                    ),
                )
                return
            await self.store.heartbeat(job)
            current.update(
                current_category=category.external_id,
                current_page=number,
                current_url=category.url if target == "button" else target,
            )
            await progress(job, **status("Открытие страницы каталога"))

        async def save(key, entry, items):
            current.update(current_url=entry["url"])
            record(entry, checkpoints.get(key, []))
            await self.store.save(
                job,
                key,
                entry,
                items,
                status("Контрольная выборка MCP" if control else "Сбор страниц каталога"),
            )

        await progress(job, **status("Открытие каталога"))
        pending = counts["completed"] + counts["failed_categories"] < len(categories)
        if control:
            pending = not checkpoints.get(PLAN) or counts["cards_saved"] != counts["planned_cards"]
        if pending:
            try:
                async with tabs(self.browser, network) as pages:
                    await Crawl(network, region, save, before=before).run(
                        pages, categories, checkpoints
                    )
            except Stop as exc:
                await self.store.blocked(job, exc, network.report)
                raise

        if not seen:
            raise SourceFormatError(
                failures[0]["error"]
                if failures
                else "Нет подтверждённых товаров. Предыдущий каталог сохранён"
            )
        if not control:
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
                if control:
                    if len(group) != 1 or group[0]["code"] not in seen:
                        raise SourceFormatError("Дубль или посторонняя карточка в снимке MCP")
                    seen.remove(group[0]["code"])
                    data = verified(group[0], group[0]["code"], region)
                    data.update(
                        categories=[data["category"]] if data["category"] else [],
                        locations=[{k: data[k] for k in ("category_url", "page", "observed_at")}],
                    )
                else:
                    data = consolidate(group)
                counts["price_discrepancies"] += int("price_conflicts" in data)
                counts["retail_prices"] += int(bool(data["retail"]))
                counts["missing_prices"] += int(not data["retail"])
                counts["product_rows"] += 1
                out.write(json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n")
        if counts["product_rows"] != counts["unique_codes"]:
            raise SourceFormatError("Не совпало число кодов в снимке и на страницах")
        report = status(
            mcp.PARTIAL if control else "Неполный обход" if failures else "Обход завершён"
        )
        report["categories_without_counter"] = without_counter
        return SourcePriceList(
            None,
            Rows(path, config),
            [],
            dict(report, file_format="jsonl", registry=meta, network=dict(network.report)),
            [],
            VERSION,
        )
