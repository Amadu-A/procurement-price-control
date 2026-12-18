# app/infrastructure/kimi.py
"""Закрытый клиент Kimi. Один вызов поиска, без перенаправлений и повторов."""

import asyncio
import json
import math
import os
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.application.kimi_port import KimiError, query
from app.application.source_ports import SourceAccessError
from app.domain.specification_online import document_link
from app.infrastructure.seller_pages import search_price
from app.infrastructure.sources.http import retry_delay
from app.infrastructure.specification_web import public_link

_API = "https://api.moonshot.ai/v1/"
PROMPT = """Найди до 5 самых дешёвых подходящих предложений российских продавцов.
Сначала точный товар, затем технически подходящие аналоги. Артикул аналога может отличаться.
Дай прямые карточки конкретных товаров с ценой и единицей продажи.
Исключи PDF, инструкции, документацию, статьи, категории, поиск и общие каталоги.
Сравни цены за одинаковую единицу. Не выдумывай данные.
Верни только JSON {"offers":[{"supplier":"…","url":"…","price":"…"}]}.
Если ничего нет, верни {"offers":[]}."""

_PRIVATE = re.compile(
    r"(?i)(?:\b(?:authorization|bearer|basic\s+[a-z0-9+/]{12,}|private[ _-]?key)\b"
    r"|(?:\b|_)(?:api[ _-]?key|token|key|password|passwd|secret|токен|пароль|секрет|ключ)\s*['\"]?\s*[:=]"
    r"|(?:password|пароль|токен|api[ _-]?key)\s+\S+"
    r"|\b(?:sk[-_]|gh[pousr]_|AKIA)[a-z0-9_-]{10,}|\beyJ[\w-]+\.[\w-]+\."
    r"|\b[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}\b"
    r"|://|\\\\|(?:^|\s)//|\blocalhost\b|\.(?:local|internal|lan|intranet)\b"
    r"|\b(?:\d{1,3}\.){3}\d{1,3}\b|[\w.+-]{1,128}@[\w.-]{1,255}\.[\w-]+)"
)
_FIELDS = {"name", "brand", "article", "unit", "quantity", "region"}


def safe_input(payload: dict) -> bool:
    """Отправляем только поля товара. Подозрительную строку пропускаем целиком."""
    return (
        isinstance(payload, dict)
        and set(payload) <= _FIELDS
        and isinstance(payload.get("name"), str)
        and bool(payload["name"].strip())
        and (
            payload.get("quantity") is None
            or (
                isinstance(payload["quantity"], str)
                and re.fullmatch(
                    r"[0-9]+(?:[.,][0-9]+)?(?: или [0-9]+(?:[.,][0-9]+)?)*", payload["quantity"]
                )
            )
        )
        and all(
            value is None
            or (isinstance(value, str) and len(value) <= 32000 and not _PRIVATE.search(value))
            for value in payload.values()
        )
    )


class _Offer(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, str_strip_whitespace=True, str_min_length=1
    )
    supplier: str | None = Field(max_length=512)
    url: str = Field(max_length=3000)
    price: str | None = Field(max_length=512)


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _objects(value) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _url(value) -> str | None:
    if not isinstance(value, str) or not 1 <= len(value) <= 3000:
        return None
    try:
        link = public_link(value)
        path = urlsplit(link).path.strip("/")
        if not path or re.search(
            r"(?i)(?:^|/)(search|poisk|blog|articles|news|video)(?:/|$)", path
        ):
            return None
        return link
    except (ValueError, SourceAccessError):
        return None


def _counter(data: dict, name: str) -> int:
    value = data.get(name)
    return value if type(value) is int and 0 <= value <= 10**9 else 0


def _known_usage(data: dict) -> bool:
    usage = _object(data.get("usage"))
    return all(
        type(usage.get(k)) is int and 0 <= usage[k] <= 10**9
        for k in ("input_tokens", "output_tokens")
    )


def _metrics(data: dict, calls: list[dict]) -> dict:
    usage = _object(data.get("usage"))
    details = _object(usage.get("input_tokens_details"))
    return dict(
        requests=1,
        web_search_call=len(calls),
        input_tokens=_counter(usage, "input_tokens"),
        cached_tokens=_counter(details, "cached_tokens"),
        cache_write_tokens=_counter(details, "cache_write_tokens"),
        output_tokens=_counter(usage, "output_tokens"),
        reasoning_tokens=_counter(_object(usage.get("output_tokens_details")), "reasoning_tokens"),
    )


def _sources(items, mode):
    """Каждый безопасный адрес сохраняет исходные ранги и контекст вхождений."""
    sources = {}
    rejected = []
    for rank, item in enumerate(items, 1):
        digest = sha256(str(item.get("url") or "").encode("utf-8", "replace")).hexdigest()
        try:
            url = public_link(item.get("url"))
        except (ValueError, SourceAccessError):
            rejected.append(
                dict(rank=rank, mode=mode, url_hash=digest, reason="Недопустимый адрес источника")
            )
            continue
        origin = dict(
            rank=rank,
            mode=mode,
            url_hash=digest,
            **{
                k: item[k][:limit]
                for k, limit in (
                    ("title", 512),
                    ("snippet", 1600),
                    ("text", 12000),
                    ("site_name", 256),
                    ("date", 80),
                )
                if isinstance(item.get(k), str)
            },
        )
        hit = sources.setdefault(url, dict(url=url, price=None, supplier=None, origins=[]))
        hit["origins"].append(origin)
        if mode == "search_basic" and len(hit["origins"]) == 1:
            hint = search_price(origin.get("snippet"), snippet=True)
            if not hint["price"]:
                hint = search_price(origin.get("text"), snippet=True)
            hit.update(
                product_name=origin.get("title", ""),
                supplier=origin.get("site_name", ""),
                date=origin.get("date", ""),
                **hint,
            )
        if document_link(url):
            hit["non_product"] = "Документ вместо карточки товара"
        elif not _url(url):
            hit["non_product"] = True
    return sources, rejected


def _parse_search(data: dict) -> dict:
    output = _objects(data.get("output"))
    calls = [x for x in output if x.get("type") == "web_search_call"]
    metrics = _metrics(data, calls)
    if not calls:
        raise KimiError("no_search", "Kimi не вызвал веб-поиск", metrics=metrics)
    completed = [x for x in calls if x.get("status") == "completed"]
    if not completed:
        raise KimiError("search_failed", "Веб-поиск Kimi не завершён", metrics=metrics)
    items = [
        item
        for call in completed
        for item in _objects(_object(call.get("action")).get("sources"))
        if item.get("type", "url") == "url"
    ]
    sources, rejected = _sources(items, "responses_lite")
    metrics["sources"] = len(items)
    if not sources:
        if rejected:
            return dict(
                offers=[],
                excluded=rejected,
                errors=["Все адреса источников отклонены"],
                generation_error="no_sources",
                metrics=metrics,
            )
        raise KimiError(
            "no_sources", "Kimi не вернул допустимых источников поиска", metrics=metrics
        )
    try:
        result = _recommendations(data, output, sources, metrics)
    except KimiError as failure:
        result = _recover(sources, metrics, str(failure), failure.code)
    if rejected:
        result["excluded"] = rejected
    return result


def _recover(sources, metrics, problem, code="truncated"):
    """Если генерация не удалась, проверяем ссылки независимо от неё."""
    metrics.update(recovered=1, valid_json=0)
    return dict(
        offers=list(sources.values()),
        errors=[problem + ". Проверяем источники поиска"],
        generation_error=code,
        metrics=metrics,
    )


def _recommendations(data, output, sources, metrics):
    messages = [x for x in output if x.get("type") == "message"]
    content = [part for m in messages for part in _objects(m.get("content"))]
    partial = data.get("status") == "incomplete" or any(
        m.get("status") == "incomplete" for m in messages
    )
    if partial:
        metrics["truncated"] = 1
    if any(x.get("type") == "refusal" for x in content):
        raise KimiError("refused", "Kimi отказался обработать позицию", metrics=metrics)
    if data.get("status") not in ("completed", "incomplete") or any(
        m.get("status") not in (None, "completed", "incomplete") for m in messages
    ):
        raise KimiError("invalid", "Ответ Kimi не завершён", metrics=metrics)
    text = "".join(
        p["text"]
        for p in content
        if p.get("type") == "output_text" and isinstance(p.get("text"), str)
    ).strip()
    if not text:
        metrics["missing_message"] = 1
    if partial:
        return _recover(sources, metrics, "Ответ Kimi усечён")
    if not text:
        raise KimiError(
            "no_message",
            "Поиск Kimi выполнен, но итоговый ответ с предложениями отсутствует",
            metrics=metrics,
        )
    try:
        document = json.loads(text)
    except (ValueError, RecursionError):
        if text.startswith("{") and not text.endswith("]}"):
            metrics["truncated"] = 1
            return _recover(sources, metrics, "Обрезан JSON ответа Kimi")
        raise KimiError(
            "json", "Kimi вернул некорректный JSON предложений", metrics=metrics
        ) from None
    items = _object(document).get("offers")
    if not isinstance(items, list) or len(document) != 1:
        raise KimiError("schema", "Kimi не вернул объект с массивом offers", metrics=metrics)
    offers = {}
    broken = foreign = 0
    for index, item in enumerate(items[:5], 1):
        try:
            offer = _Offer.model_validate(item)
        except ValidationError:
            broken += 1
            continue
        url = _url(offer.url)
        if url not in sources:
            foreign += 1
            continue
        offers.setdefault(
            url,
            dict(
                sources[url],
                recommendation=index,
                supplier=offer.supplier,
                **search_price(offer.price),
            ),
        )
    metrics.update(
        rejected=len(items) - len(offers), valid_json=int(not broken and len(items) <= 5)
    )
    errors = []
    if foreign:
        errors.append("Ссылка отсутствует среди источников Kimi или небезопасна")
    if broken:
        errors.append("Неверные поля предложения Kimi")
    if len(items) > 5:
        errors.append("Kimi вернул более пяти предложений")
    if errors and not offers:
        raise KimiError(
            "no_verified_urls" if foreign else "schema", " · ".join(errors), metrics=metrics
        )
    if not offers:
        metrics["recovered"] = 1
    for url, hit in sources.items():
        offers.setdefault(url, hit)
    return dict(
        offers=list(offers.values()),
        metrics=metrics,
        errors=errors,
        generation_error=("schema" if broken else "no_verified_urls" if foreign else None),
    )


def _parse_basic(data: dict) -> dict:
    """Платность зависит от сырой выдачи, а не от результата проверки ссылок."""
    items = data.get("search_results")
    if not isinstance(items, list):
        raise KimiError(
            "invalid", "Некорректный ответ Search Basic", metrics=dict(requests=1, unknown_cost=1)
        )
    hits, excluded = _sources(_objects(items), "search_basic")
    metrics = dict(
        requests=1,
        basic_search=int(bool(items)),
        basic_empty=int(not items),
        sources=len(items),
        rejected=len(items) - len(hits),
        input_tokens=0,
        output_tokens=0,
        cached_tokens=0,
        reasoning_tokens=0,
        web_search_call=0,
    )
    errors = ["Search Basic не вернул допустимых прямых ссылок"] if items and not hits else []
    return dict(offers=list(hits.values()), metrics=metrics, errors=errors, excluded=excluded)


def _failure(status: int, data: dict, retry: str | None, *, balance: bool) -> KimiError:
    """У провайдера в тексте ошибки может быть запрос или токен. Не копируем его даже в лог."""
    error = _object(data.get("error")) or data
    code = " ".join(str(error.get(k, "")) for k in ("code", "type")).lower()
    if "content_filter" in code:
        return KimiError("refused", "Kimi отклонил позицию по правилам обработки содержимого")
    if "exceeded_current_quota" in code or "insufficient_quota" in code or status == 402:
        return KimiError("quota", "Недостаточно средств Kimi. Пополните баланс и продолжите поиск")
    if status == 401 or any(
        t in code
        for t in ("authentication", "invalid_api_key", "incorrect_api_key", "invalid_auth")
    ):
        return KimiError(
            "auth",
            f"Международная платформа Kimi отклонила ключ. Проверьте ключ и регион · HTTP {status}",
        )
    if status == 403:
        if "ip is not allowed" in str(error.get("message", "")).lower():
            return KimiError(
                "auth", "IP сервера отсутствует в списке разрешённых адресов Kimi · HTTP 403"
            )
        return KimiError(
            "auth" if balance else "model",
            "Нет доступа к запрошенному API Kimi для этого аккаунта · HTTP 403",
        )
    if status == 429:
        delay = math.ceil(retry_delay(retry)) if retry else 60
        return KimiError(
            "rate", "Kimi временно ограничил частоту запросов", retry_after=max(delay, 1)
        )
    if not balance and (
        status == 404
        or "model" in code
        or (status == 400 and "model" in str(error.get("message", "")).lower())
    ):
        return KimiError(
            "model", f"Нет доступа к выбранной модели Kimi или модель не найдена · HTTP {status}"
        )
    if status >= 500:
        return KimiError("network", f"Kimi временно недоступен · HTTP {status}")
    if status != 200:
        return KimiError("invalid", f"Kimi отклонил запрос · HTTP {status}")
    return KimiError("invalid", "Kimi сообщил об ошибке выполнения запроса")


def _amount(value) -> str:
    if type(value) not in (int, Decimal) or len(str(value)) > 64:
        raise KimiError("invalid", "Некорректная сумма в ответе Kimi")
    number = Decimal(value)
    if not number.is_finite() or not -28 <= number.as_tuple().exponent <= 28:
        raise KimiError("invalid", "Некорректная точность баланса Kimi")
    return format(number, "f")


def _balance_result(data: dict) -> dict:
    body = _object(data.get("data"))
    if data.get("status") is not True:
        raise KimiError("invalid", "Платформа Kimi не подтвердила состояние баланса")
    amounts = {
        k: _amount(body.get(k)) for k in ("available_balance", "cash_balance", "voucher_balance")
    }
    return dict(
        amounts, checked_at=datetime.now(UTC).isoformat(), error=None, stale=False, configured=True
    )


def _unknown(message: str, *, configured=True) -> dict:
    return dict(
        available_balance=None,
        cash_balance=None,
        voucher_balance=None,
        checked_at=None,
        stale=True,
        error=message,
        configured=configured,
    )


@asynccontextmanager
async def _guard(cache: Path | None):
    """Файловая блокировка между API и worker, освобождается ОС при остановке процесса."""
    if cache is None:
        yield
        return
    cache.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with cache.with_suffix(".lock").open("a+b") as lock:
        async with asyncio.timeout(12):
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except (BlockingIOError, PermissionError):
                    await asyncio.sleep(0.05)
        yield


class KimiClient:
    """Секрет передаётся только международной платформе, карточки открывает другой транспорт."""

    def __init__(
        self, settings, storage=None, *, transport: httpx.AsyncBaseTransport | None = None
    ):
        self.settings = settings
        self.transport = transport
        self.path = storage.path("kimi-private/balance.json") if storage else None
        self._entry = {}
        self._lock = asyncio.Lock()

    @property
    def _key(self) -> str:
        return self.settings.moonshot_api_key.get_secret_value().strip()

    async def _request(self, body: dict | None = None, *, basic=False) -> dict:
        balance = body is None
        timeout = (
            min(10, self.settings.kimi_timeout_seconds)
            if balance
            else self.settings.kimi_timeout_seconds
        )
        key = self._key
        if not key:
            raise KimiError("not_configured", "Kimi не настроен")
        if not key.isascii() or not key.isprintable() or " " in key:
            raise KimiError("auth", "Некорректный формат ключа Kimi")
        headers = {"Authorization": "Bearer " + key, "Accept-Encoding": "identity"}
        try:
            async with (
                asyncio.timeout(timeout),
                httpx.AsyncClient(
                    base_url=_API,
                    trust_env=False,
                    follow_redirects=False,
                    timeout=timeout,
                    transport=self.transport,
                    headers=headers,
                ) as client,
                client.stream(
                    "GET" if balance else "POST",
                    "users/me/balance" if balance else "tools/search" if basic else "responses",
                    json=body,
                ) as response,
            ):
                limit = (
                    self.settings.kimi_basic_max_bytes
                    if basic
                    else min(2_000_000, self.settings.spec_web_max_bytes)
                )
                raw = bytearray()
                async for part in response.aiter_bytes(65536):
                    raw.extend(part)
                    if len(raw) > limit:
                        raise KimiError(
                            "invalid",
                            "Ответ Kimi превысил допустимый размер",
                            metrics=dict(oversize=1, unknown_cost=1, response_bytes=len(raw)),
                        )
        except (TimeoutError, httpx.TimeoutException):
            raise KimiError("timeout", "Истекло время ожидания ответа Kimi") from None
        except (httpx.HTTPError, OSError):
            raise KimiError("network", "Ошибка соединения с Kimi") from None
        try:
            data = _object(json.loads(raw, parse_float=Decimal))
        except (ValueError, RecursionError):
            data = {}
        if (
            response.status_code != 200
            or data.get("error")
            or data.get("status") in ("failed", False)
        ):
            problem = _failure(
                response.status_code, data, response.headers.get("retry-after"), balance=balance
            )
            if not balance and not basic:
                calls = [
                    i for i in _objects(data.get("output")) if i.get("type") == "web_search_call"
                ]
                problem.metrics.update(_metrics(data, calls))
            if not balance:
                problem.metrics.update(http_status=response.status_code, response_bytes=len(raw))
                if (
                    response.status_code >= 500
                    or response.status_code == 200
                    and not data.get("usage")
                ):
                    problem.metrics["unknown_cost"] = 1
            raise problem
        if not data or key.encode() in raw:
            raise KimiError("invalid", "Ответ Kimi отклонён при проверке")
        if not balance:
            data["_bytes"] = len(raw)
            ident = response.headers.get("x-request-id") or data.get("id")
            if (
                isinstance(ident, str)
                and re.fullmatch(r"[a-zA-Z0-9_.-]{1,140}", ident)
                and key not in ident
            ):
                data["_request_id"] = ident
        return data

    def _load(self) -> dict:
        if self.path:
            try:
                entry = json.loads(self.path.read_bytes())
                if isinstance(entry.get("value"), dict) and isinstance(
                    entry.get("expires"), (float, int)
                ):
                    self._entry = entry
            except (OSError, ValueError, AttributeError):
                pass
        if self._entry.get("account") != sha256(self._key.encode()).hexdigest():
            return {}
        return self._entry

    def _save(self, result: dict, code: str = "") -> dict:
        self._entry = dict(
            value=result,
            code=code,
            account=sha256(self._key.encode()).hexdigest(),
            expires=time() + self.settings.kimi_balance_ttl_seconds,
        )
        if self.path:
            with NamedTemporaryFile(dir=self.path.parent, delete=False) as tmp:
                tmp.write(json.dumps(self._entry).encode())
            Path(tmp.name).replace(self.path)
        return self._entry

    async def _balance(self, problem: KimiError | None = None) -> dict:
        if not self._key:
            return dict(code="not_configured", value=_unknown("Kimi не настроен", configured=False))
        async with self._lock:
            try:
                async with _guard(self.path):
                    cached = self._load()
                    if not problem and cached.get("expires", 0) > time():
                        return cached
                    if not problem:
                        try:
                            result = _balance_result(await self._request())
                            return self._save(result)
                        except KimiError as exc:
                            problem = exc
                    value = dict(
                        cached.get("value") or _unknown(str(problem)),
                        error=str(problem),
                        stale=True,
                    )
                    return self._save(value, problem.code)
            except (OSError, TimeoutError):
                return dict(code="network", value=_unknown("Кеш баланса Kimi недоступен"))

    async def balance(self) -> dict:
        return dict((await self._balance())["value"])

    def safe_input(self, payload: dict) -> bool:
        return safe_input(payload) and not any(
            self._key and self._key in (x or "") for x in payload.values()
        )

    async def search(self, payload: dict) -> dict:
        if self.settings.kimi_search_mode == "search_basic":
            return await self.basic(payload)
        return await self.lite(payload)

    async def basic(self, payload: dict) -> dict:
        return await self._paid(payload, basic=True)

    async def lite(self, payload: dict) -> dict:
        return await self._paid(payload, basic=False)

    async def _paid(self, payload: dict, *, basic: bool) -> dict:
        """Проверка баланса не запускает платную операцию. Ошибка чтения баланса не означает ноль."""
        if not self._key:
            raise KimiError("not_configured", "Kimi не настроен", metrics={"requests": 0})
        if not self.safe_input(payload):
            raise KimiError(
                "unsafe", "Внешний поиск запрещён для непубличной строки", metrics={"requests": 0}
            )
        entry = await self._balance()
        balance = entry["value"]
        if entry.get("code") in ("quota", "auth"):
            raise KimiError(entry["code"], balance["error"], metrics={"requests": 0})
        if balance["available_balance"] is not None and Decimal(balance["available_balance"]) <= 0:
            raise KimiError(
                "quota", "Пополните баланс Kimi и продолжите поиск", metrics={"requests": 0}
            )
        question = query(payload, lite=not basic)
        body = (
            dict(text_query=question, limit=5, timeout_seconds=10, include_content=True)
            if basic
            else dict(
                model=self.settings.kimi_model,
                reasoning={"effort": "low"},
                tools=[dict(type="web_search")],
                include=["web_search_call.action.sources"],
                stream=False,
                max_output_tokens=self.settings.kimi_max_output_tokens,
                instructions=PROMPT,
                input=question,
            )
        )
        data = {}
        try:
            data = await self._request(body, basic=basic)
            result = _parse_basic(data) if basic else _parse_search(data)
        except KimiError as exc:
            exc.metrics.setdefault("requests", 1)
            if data:
                exc.metrics.update(response_bytes=data["_bytes"], http_status=200)
                exc.request_id = data.get("_request_id")
            if (
                exc.code in ("timeout", "network")
                or (exc.code == "invalid" and not exc.metrics.get("http_status"))
                or (not basic and data and not _known_usage(data))
            ):
                exc.metrics["unknown_cost"] = 1
            if exc.code in ("quota", "auth"):
                await self._balance(exc)
            raise
        result["request_id"] = data.get("_request_id")
        result["metrics"].update(response_bytes=data["_bytes"], http_status=200)
        if not basic and not _known_usage(data):
            result["metrics"]["unknown_cost"] = 1
        if self._key in json.dumps(result, ensure_ascii=False):
            raise KimiError(
                "invalid", "Предложения Kimi отклонены при проверке", metrics=result["metrics"]
            )
        return result
