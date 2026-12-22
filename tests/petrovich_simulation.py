# tests/petrovich_simulation.py
"""Воспроизведение отказов, повторов и прерывания на синтетических страницах."""

import asyncio

from playwright.async_api import Error as BrowserError
from playwright.async_api import TimeoutError as BrowserTimeout

from app.infrastructure.sources.petrovich import (
    KEY as KEY,
)
from app.infrastructure.sources.petrovich import (
    MOSCOW as MOSCOW,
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
    SourceAccessError,
    SourceFormatError,
    Stop,
)
from app.infrastructure.sources.petrovich import (
    registry as registry,
)
from scripts import petrovich_archive as archive
from scripts.petrovich_archive import NEXT, extract, page_number

__all__ = ["BrowserTimeout"]


async def observe(page, seconds, network):
    data = await page.evaluate()
    if data.get("refused") or data.get("captcha"):
        raise network.page_denial("Страница проверки")
    return data


class Crawl(archive.Crawl):
    async def open(self, page, category, number, target, previous):
        network = self.network
        if network.stopped:
            raise network.stopped
        if target != "button" and page_number(category, target) != number:
            raise SourceFormatError("Разрыв последовательности страниц")
        if type(page).__module__.startswith("playwright"):
            raise AssertionError("Ожидалась тестовая вкладка")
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
