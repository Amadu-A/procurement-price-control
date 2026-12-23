# app/infrastructure/sources/petrovich_registry.py
"""Последовательный обход снимка реестра. Страница ниже — внутренний результат проверки,
а не предположение о схеме или адресе сервиса поставщика.
"""

import asyncio
import json
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from time import monotonic
from typing import Protocol
from zoneinfo import ZoneInfo

from app.application.source_ports import SourceAccessError, SourceFormatError, SourcePriceList
from app.infrastructure.sources import petrovich as p
from app.infrastructure.sources.petrovich_json import code, require

BATCH = 20
MOSCOW = ZoneInfo("Europe/Moscow")


@dataclass(frozen=True)
class Page:
    section: str
    city: str
    number: int
    kind: str
    total: int
    size: int
    codes: tuple[str, ...]
    cursor: str | None = None
    following: str | None = None


class Session(Protocol):
    async def page(self, section: str, number: int, cursor: str | None) -> Page: ...
    async def card(self, ident: str) -> dict: ...


class Provider(Protocol):
    """Только проверенные результаты одной изолированной московской сессии."""

    def restriction(self) -> str: ...
    def session(self, job: dict) -> AbstractAsyncContextManager[Session]: ...


@dataclass
class Section:
    ident: str
    number: int = 1
    cursor: str | None = None
    total: int | None = None
    size: int | None = None
    done: bool = False
    seen: set[str] = field(default_factory=set)
    cursors: set[str] = field(default_factory=set)
    signatures: set[tuple[str, ...]] = field(default_factory=set)

    def check(self, page: Page) -> None:
        require(isinstance(page, Page), "Не подтверждена структура страницы")
        require(page.section == self.ident and page.city == "msk", "Неверный раздел или регион")
        require(
            not self.done
            and type(page.number) is int
            and page.number == self.number
            and page.cursor == self.cursor,
            "Повтор или пропуск страницы",
        )
        require(
            type(page.total) is int
            and page.total >= 0
            and type(page.size) is int
            and page.size > 0
            and (self.total is None or (page.total, page.size) == (self.total, self.size)),
            "Изменился счётчик или размер страницы",
        )
        require(
            isinstance(page.codes, tuple) and len(page.codes) <= page.size,
            "Размер выдачи не подтверждён",
        )
        require(all(isinstance(x, str) and code(x) == x for x in page.codes), "Неверный SKU")
        if page.kind in ("empty", "navigation"):
            require(
                not page.codes and not page.total and page.following is None and self.number == 1,
                "Неподтверждённый пустой или навигационный раздел",
            )
        else:
            require(page.kind in ("products", "mixed") and page.codes, "Нет подтверждённой выдачи")
            signature = tuple(sorted(page.codes))
            require(
                signature not in self.signatures and set(page.codes) - self.seen, "Повтор страницы"
            )
            self.signatures.add(signature)
        self.total, self.size = page.total, page.size
        self.seen.update(page.codes)
        if page.following is not None:
            require(
                isinstance(page.following, str)
                and 0 < len(page.following) <= 2048
                and page.following not in self.cursors,
                "Повтор или ошибка курсора",
            )
            require(len(self.seen) < page.total, "Лишняя страница по счётчику")
            self.cursors.add(page.following)
        else:
            require(len(self.seen) == page.total, "Неполная выдача или расхождение со счётчиком")
            self.done = True
        self.cursor = page.following
        self.number += 1


class Pace:
    """Общий интервал для списков, карточек и повторов, включая новую сессию."""

    def __init__(self):
        self.last = monotonic()

    async def wait(self):
        await asyncio.sleep(max(0, self.last + 2 - monotonic()))
        self.last = monotonic()


async def request(pace: Pace, check: Callable[[], Awaitable], operation, *args):
    for attempt in range(3):
        await pace.wait()
        await check()
        pace.last = monotonic()
        try:
            async with asyncio.timeout(90):
                return await operation(*args)
        except p.Stop:
            raise
        except (json.JSONDecodeError, UnicodeError) as error:
            raise SourceFormatError("Повреждён JSON каталога") from error
        except (SourceAccessError, TimeoutError) as error:
            status = getattr(error, "http_status", None)
            delay = getattr(error, "retry_after", 0)
            if (
                status in (401, 403, 406, 429)
                or delay
                or attempt == 2
                or not getattr(error, "temporary", True)
            ):
                raise p.Stop(
                    str(error) or "Тайм-аут ответа каталога",
                    status,
                    denied=status in (401, 403, 406, 429),
                    retry_after=delay or None,
                ) from error
            await asyncio.sleep(2 ** (attempt + 1))


def raw_card(data: dict, ident: str) -> dict:
    item = p.verified(data, ident, "Москва")
    origin = item["origin"]
    require(
        origin.get("tool") == "petrovich_card"
        and origin.get("cached") is False
        and origin.get("status") == 200
        and origin.get("state") == 20001
        and origin.get("price_field") == "price_rub"
        and origin.get("unit_field") == "unit_title",
        "Нет свежего подтверждения MCP",
    )
    require(item["unit"] or item.get("retail") is None, "Не подтверждена единица розницы")
    require(
        bool(item.get("name")) and "retail" in item and item.get("price_quantity") == "1",
        "Нет названия или основной единицы цены",
    )
    return item


class Registry:
    """План, страницы, карточки и отметки публикации принадлежат одному заданию."""

    def __init__(self, store, publication, provider: Provider, job: dict, source: dict):
        self.store, self.publication, self.provider = store, publication, provider
        self.job, self.source = job, source
        self.pace = Pace()
        self.counts = Counter(
            completed=0,
            failed_categories=0,
            pages=0,
            unique_codes=0,
            duplicates=0,
            cards_requested=0,
            cards_saved=0,
            cards_failed=0,
            retail_prices=0,
            missing_prices=0,
            no_specs=0,
            specs=0,
            pairs=0,
            empty=0,
            navigation=0,
        )
        self.locations = defaultdict(list)
        self.cards = set()
        self.sections = {}
        self.batch = []
        self.position = {}
        self.published = {}
        self.started = job["created_at"]
        self.stage = "Проверка плана"
        self.failures = int(job["progress"].get("errors", 0))

    def status(self, stage):
        self.stage = stage
        elapsed = (datetime.now(UTC) - self.started).total_seconds()
        total = len(self.sections)
        result = dict(
            self.counts,
            **self.published,
            **self.position,
            stage=stage,
            coverage="registry",
            categories=total,
            errors=self.failures,
            region="Москва",
            incomplete=True,
            pending_cards=len(self.locations) - len(self.cards),
            elapsed_seconds=int(elapsed),
        )
        done = self.counts["completed"]
        if done and self.published.get("batches", 0) >= 2:
            result["estimated_seconds_left"] = max(0, round(elapsed * (total - done) / done))
        return result

    def track(self, page: Page):
        part = self.sections[page.section]
        part.check(page)
        self.counts["pages"] += 1
        if part.done:
            self.counts["completed"] += 1
            self.counts[page.kind] += 1
        for ident in page.codes:
            locations = self.locations[ident]
            if locations:
                self.counts["duplicates"] += 1
            if not locations or locations[-1] != (page.section, page.number):
                locations.append((page.section, page.number))
        self.counts["unique_codes"] = len(self.locations)

    def track_card(self, entry):
        ident = entry["code"]
        require(
            ident in self.locations and ident not in self.cards, "Дубль или посторонняя карточка"
        )
        self.cards.add(ident)
        self.counts["cards_saved"] += 1
        self.counts["specs"] += entry["specs"]
        self.counts["pairs"] += entry["pairs"]
        self.counts["extra_specs"] += entry.get("extra_specs", 0)
        self.counts["empty_values"] += entry.get("empty_values", 0)
        self.counts["no_specs"] += int(not entry["pairs"])
        self.counts["retail_prices" if entry["priced"] else "missing_prices"] += 1

    async def restore(self, ids):
        self.sections = {key: Section(key) for key in ids}
        async for record in self.publication.restore(self.job, ids):
            key, entry, rows = record
            if entry["state"] == "page":
                require(key in self.sections and entry["section"] == key, "Посторонний раздел")
                require(
                    entry.get("sequence") == self.counts["pages"] + 1,
                    "Нарушена последовательность сохранённых страниц",
                )
                self.track(
                    Page(
                        **{
                            k: v
                            for k, v in entry.items()
                            if k in Page.__annotations__ and k != "codes"
                        },
                        codes=tuple(entry["codes"]),
                    )
                )
            else:
                require(
                    key == "card-" + entry["code"] and entry["state"] in ("card", "published"),
                    "Устаревшая контрольная точка",
                )
                self.track_card(entry)
                if entry["state"] == "card":
                    self.batch.append(raw_card(rows[0], entry["code"]))
        self.counts["cards_requested"] = len(self.cards)
        self.published = await self.publication.metrics(self.job)
        require(
            len(self.cards) == self.published.get("cards_published", 0) + len(self.batch),
            "Расхождение контрольных точек с публикацией",
        )

    async def flush(self):
        if not self.batch:
            return
        first = self.published.get("cards_published", 0) + 1
        rows = []
        for n, item in enumerate(self.batch, first):
            links = self.locations[item["code"]]
            item.update(categories=list(dict.fromkeys(key for key, _ in links)), locations=links)
            rows.append(p.row(item, n, self.source["config"]))
        parsed = SourcePriceList(None, rows, [], {}, [], p.REGISTRY_VERSION)
        self.published = await self.publication.publish(
            self.job, self.source, parsed, self.status("Публикация карточек")
        )
        self.batch.clear()

    async def fetch_card(self, session, ident):
        self.position["current_code"] = ident
        self.counts["cards_requested"] += 1
        self.stage = "Получение карточки"
        item = raw_card(await request(self.pace, self.check, session.card, ident), ident)
        item["observed_at"] = datetime.now(UTC).isoformat()
        entry = dict(
            code=ident,
            state="card",
            sequence=len(self.cards) + 1,
            number=1,
            observed_at=item["observed_at"],
            pairs=len(item["param"]),
            extra_specs=item.get("extra_specs", 0),
            empty_values=item.get("empty_values", 0),
            specs=len(item["specs"]) + item.get("extra_specs", 0),
            priced=item["retail"] is not None,
        )
        self.track_card(entry)
        await self.store.save(
            self.job, "card-" + ident, entry, [item], self.status("Карточка сохранена")
        )
        self.batch.append(item)
        if len(self.batch) >= BATCH:
            await self.flush()

    async def check(self):
        await self.store.heartbeat(self.job)

    async def walk(self, session):
        for ident in self.locations:
            if ident not in self.cards:
                await self.fetch_card(session, ident)
        await self.flush()
        for part in self.sections.values():
            while not part.done:
                self.position = dict(current_category=part.ident, current_page=part.number)
                self.stage = "Получение страницы"
                page = await request(
                    self.pace, self.check, session.page, part.ident, part.number, part.cursor
                )
                require(
                    isinstance(page, Page) and page.section == part.ident, "Ответ другого раздела"
                )
                self.track(page)
                entry = dict(
                    asdict(page),
                    state="page",
                    sequence=self.counts["pages"],
                    observed_at=datetime.now(UTC).isoformat(),
                )
                await self.store.save(
                    self.job, part.ident, entry, [], self.status("Страница сохранена")
                )
                for ident in page.codes:
                    if ident not in self.cards:
                        await self.fetch_card(session, ident)
                await self.flush()

    async def run(self, ids):
        try:
            await self.restore(ids)
            await self.flush()
            if len(self.cards) < len(self.locations) or self.counts["completed"] != len(ids):
                async with self.provider.session(self.job) as session:
                    await self.walk(session)
            await self.flush()
            require(
                bool(self.cards)
                and self.cards == self.locations.keys()
                and self.counts["completed"] == len(ids),
                "Не подтверждена полнота списка",
            )
            await self.publication.finish(
                self.job, self.source, self.status("Реестр обработан"), self.locations
            )
        except (p.Stop, SourceFormatError) as error:
            self.failures += 1
            self.counts["failed_categories"] = int(self.stage == "Получение страницы")
            self.counts["cards_failed"] = int(self.stage == "Получение карточки")
            await self.store.queue.progress(self.job, **self.status("Обход прерван"))
            if isinstance(error, p.Stop):
                await self.store.blocked(self.job, error, {})
            raise
