# app/infrastructure/sources/petrovich_mcp.py
"""Адаптация CDP штатных инструментов 3.0.1 к одной уже открытой вкладке службы."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from app.infrastructure.sources import petrovich as p
from app.infrastructure.sources import petrovich_json as data

VERSION = "3.0.1"
TOOLS = {"petrovich_search", "petrovich_card"}


def sdk_modules():
    """Пакеты коннектора установлены только в отдельном окружении службы хоста."""
    from petrovich_connector.settings import PetrovichSettings

    PetrovichSettings.model_config["env_file"] = None
    from fastmcp import Client
    from mcp_core.transport import chrome_cdp
    from petrovich_connector import server

    settings = server._settings
    if (
        server.SERVER_VERSION != VERSION
        or server.HOME_URL != p.MOSCOW
        or settings.city_code != "msk"
        or settings.min_gap < 2
        or settings.cache_ttl != 0
        or not 0 < settings.max_body_bytes <= 4_000_000
    ):
        raise p.Stop("Несовместимая версия или конфигурация MCP")
    return server, Client, chrome_cdp


async def check_tools():
    sdk, client, _ = sdk_modules()
    async with client(sdk.mcp) as c:
        if not TOOLS.issubset({t.name for t in await c.list_tools()}):
            raise p.Stop("Нет обязательных инструментов MCP")


def validate_url(url, ident):
    address = urlsplit(url)
    params = {"city_code": ["msk"], "client_id": ["pet_site"]}
    if ident:
        path = "/catalog/v5/products/" + data.code(ident)
    else:
        path = "/catalog/v5/search-d"
        params.update(q=[data.QUERY], limit=[str(data.LIMIT)], sort=["natural_desc"], offset=["0"])
    if (
        address.scheme != "https"
        or address.netloc != "api.petrovich.ru"
        or address.path != path
        or address.fragment
        or parse_qs(address.query, keep_blank_values=True) != params
    ):
        raise p.Stop("Не согласован адрес или регион вызова MCP")


class Binding:
    """Коннектор строит запрос и исполняет свой JS. Сверяем ответ в памяти до его сокращения."""

    def __init__(self, watch, sdk):
        self.watch = watch
        self.sdk = sdk
        self.last = monotonic()
        self.reset(None)

    def reset(self, ident):
        self.ident = ident
        self.body = None
        self.status = None
        self.failure = None

    @asynccontextmanager
    async def open_page(self, url, **options):
        if url != p.MOSCOW or options.get("allowed_hosts") != self.sdk.ALLOWED_HOSTS:
            raise p.Stop("Изменился контракт вкладки MCP")
        yield self

    async def evaluate(self, script, args):
        try:
            if script != self.sdk._INPAGE_FETCH_JS or self.status is not None:
                raise p.Stop("Неожиданный сценарий MCP")
            validate_url(args[0], self.ident)
            await asyncio.sleep(max(0, self.last + self.sdk._settings.min_gap - monotonic()))
            await self.watch.ready()
            self.last = monotonic()
            raw = await self.watch.page.evaluate(script, args)
            self.watch.check()
            envelope = json.loads(raw)
            status = self.status = envelope["status"]
            body = envelope["body"]
            if status in (401, 403, 406, 429) or self.sdk.parser.looks_like_challenge(body):
                received = datetime.now(UTC)
                kind, until = p.supplier_retry(envelope.get("retryAfter"), received)
                self.failure = p.Stop(
                    f"Проверка сессии MCP · HTTP {status}",
                    status,
                    denied=True,
                    observed_at=received,
                    retry_after_kind=kind,
                    retry_at=until,
                )
            elif status == 200:
                self.body = json.loads(body)
            elif envelope.get("retryAfter"):
                received = datetime.now(UTC)
                kind, until = p.supplier_retry(envelope["retryAfter"], received)
                self.failure = p.Stop(
                    f"Временная остановка MCP · HTTP {status}",
                    status,
                    observed_at=received,
                    retry_after_kind=kind,
                    retry_at=until,
                )
            return raw
        except p.Stop as exc:
            self.failure = exc
            raise
        except (ValueError, TypeError, KeyError):
            self.failure = p.Stop("Некорректный JSON транспорта MCP")
            raise self.failure from None


class Catalog:
    def __init__(self, client, binding):
        self.client = client
        self.binding = binding
        self.found = None
        self.completed = set()

    async def call(self, ident=None):
        binding = self.binding
        binding.reset(ident)
        tool = "petrovich_card" if ident else "petrovich_search"
        args = (
            dict(product_id_or_url=ident)
            if ident
            else dict(query=data.QUERY, page=1, limit=data.LIMIT, sort="relevance")
        )
        binding.watch.network.report[tool] += 1
        try:
            async with asyncio.timeout(45):
                answer = await self.client.call_tool(tool, args)
            result = answer.structured_content or json.loads(answer.content[0].text)
        except Exception:
            binding.watch.check()
            if binding.failure:
                raise binding.failure from None
            if binding.status == 404:
                raise p.SourceFormatError("Карточка не найдена · HTTP 404") from None
            if binding.status in (408, 500, 502, 503, 504):
                raise p.SourceAccessError(
                    f"{tool} · HTTP {binding.status}", binding.status
                ) from None
            if binding.status == 200 and ident and binding.body is not None:
                raise p.SourceFormatError("Коннектор отклонил данные карточки") from None
            raise p.Stop(f"Не получен проверенный ответ {tool}", binding.status) from None
        binding.watch.check()
        if binding.failure:
            raise binding.failure
        if not isinstance(result, dict) or binding.status != 200 or binding.body is None:
            raise p.Stop(f"Нет свежего JSON {tool}", binding.status)
        await binding.watch.ready()
        if ident:
            item = data.card(binding.body, result, ident, binding.sdk.parser._clean_text)
            self.completed.add(ident)
            return {"item": item}
        output = data.search(binding.body, result)
        self.found = output["found"]
        return output

    async def request(self, request):
        if request == {"action": "search"} and self.found is None:
            return await self.call()
        if set(request) != {"action", "code", "found"} or request["action"] != "card":
            raise p.Stop("Запрос вне реестра операций MCP")
        found = request["found"]
        allowed = p.control_codes(found)
        # После рестарта worker передаёт ранее подтверждённую выдачу из контрольной точки.
        if self.found is None:
            self.found = found
        ident = data.code(request["code"])
        if found != self.found or ident not in allowed or ident in self.completed:
            raise p.Stop("Карточка вне подтверждённой выборки или повтор")
        return await self.call(ident)


@asynccontextmanager
async def catalog(watch):
    """Только внутри эксклюзивного сеанса отдельного процесса. Не открывать новых вкладок."""
    sdk, client, chrome = sdk_modules()
    bound = Binding(watch, sdk)
    original = chrome.open_page
    previous = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        chrome.open_page = bound.open_page
        async with client(sdk.mcp) as local:
            yield Catalog(local, bound)
    finally:
        chrome.open_page = original
        logging.disable(previous)
