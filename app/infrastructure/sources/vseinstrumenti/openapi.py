# app/infrastructure/sources/vseinstrumenti/openapi.py
"""Два метода чтения корпоративного OpenAPI с проверкой TLS и ограничением запросов."""

import json
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from threading import BoundedSemaphore, Lock
from time import monotonic, sleep

import httpx
from pydantic import SecretStr

from app.application.source_ports import SourceAccessError, SourceDownload, SourceFormatError
from app.application.vi_openapi import profile
from app.application.vi_products import RejectedSearch
from app.infrastructure.sources.http import PinnedTransport, limited_chunks, retry_delay
from app.infrastructure.sources.vseinstrumenti.catalog_parser import MAX_ZIP, inspect_catalog


class OpenAPI:
    def __init__(
        self, token: SecretStr, timeout: int, transport=PinnedTransport, *, window=None
    ) -> None:
        self.token = token
        self.timeout = timeout
        self.transport = transport
        self.lock = Lock()
        self.window = window
        self.slots = BoundedSemaphore(1)
        self.next_request = 0.0
        self._catalog_client = None
        self._cycle = None

    def close(self):
        if self._catalog_client is not None:
            self._catalog_client.close()
            self._catalog_client = None

    @contextmanager
    def connection(self, base, cycle):
        """Сессия только для последовательных страниц фиксированного API. Cookies не переносим."""
        options = dict(trust_env=False, follow_redirects=False, timeout=self.timeout)
        if not cycle:
            with httpx.Client(transport=self.transport(), **options) as client:
                yield client
            return
        if cycle != self._cycle:
            self.close()
            self._cycle = cycle
        if self._catalog_client is None:
            transport = (
                PinnedTransport(single_host=httpx.URL(base).host)
                if self.transport is PinnedTransport
                else self.transport()
            )
            self._catalog_client = httpx.Client(transport=transport, **options)
        try:
            self._catalog_client.cookies.clear()
            yield self._catalog_client
        except BaseException:
            self.close()
            raise

    def throttle(self) -> None:
        # Только автономные тестовые клиенты. Рабочий клиент использует окно БД.
        with self.lock:
            wait = self.next_request - monotonic()
            if wait > 0:
                sleep(wait)
            self.next_request = monotonic() + 0.8

    @contextmanager
    def response(self, source: dict, method: str, *, params=None, validators=None) -> Iterator:
        base = source["url"]
        profile(base, source["config"])
        if method not in {"catalog", "products"}:
            raise ValueError("Неизвестный метод чтения OpenAPI")
        secret = self.token.get_secret_value()
        if not secret or not secret.isascii() or not all(32 < ord(c) < 127 for c in secret):
            raise SourceAccessError("Для OpenAPI требуется действительный VI_OPENAPI_TOKEN")
        headers = {"Authorization": "Bearer " + secret, "Accept-Encoding": "identity"}
        url = f"{base}/v1/{method}"
        if validators and validators.url == url:
            for name, value in (
                ("If-None-Match", validators.etag),
                ("If-Modified-Since", validators.last_modified),
            ):
                if value:
                    headers[name] = value
        try:
            cycle = source.get("_vi_cycle")
            with self.slots, self.connection(base, cycle) as client:
                for attempt in range(2):
                    if not self.window:
                        self.throttle()
                    with ExitStack() as stack:
                        note = stack.enter_context(
                            self.window.slot(method, cycle, source["_vi_trace"])
                            if self.window and "_vi_trace" in source
                            else self.window.slot(method, cycle)
                            if self.window
                            else nullcontext()
                        )
                        try:
                            result = stack.enter_context(
                                client.stream("GET", url, params=params, headers=headers)
                            )
                        except (httpx.TimeoutException, httpx.NetworkError):
                            if method == "products" and not cycle and not attempt:
                                if note:
                                    note(None, 2)
                                else:
                                    sleep(2)
                                continue
                            raise
                        status = result.status_code
                        if note:
                            cooldown = (
                                max(
                                    60 if status == 429 else 2,
                                    retry_delay(result.headers.get("Retry-After")),
                                )
                                if status == 429 or status >= 500
                                else 0
                            )
                            note(status, cooldown)
                        if status == 200 or (
                            status == 304 and any(k.startswith("If-") for k in headers)
                        ):
                            if (
                                result.headers.get("Content-Encoding", "identity").lower()
                                != "identity"
                            ):
                                raise SourceFormatError(
                                    "Поставщик вернул непредусмотренное HTTP-сжатие OpenAPI", status
                                )
                            yield result
                            return
                        # Текст ответа может содержать коммерческие сведения или реквизиты.
                        fragment = next(result.iter_bytes(8192), b"")
                        try:
                            diagnostic = str(json.loads(fragment)).casefold()
                        except (ValueError, UnicodeError):
                            diagnostic = fragment.decode("utf8", "ignore").casefold()

                        if (
                            status in (401, 403)
                            or status >= 400
                            and any(
                                word in diagnostic
                                for word in ("auth", "token", "токен", "авторизац", "аутентификац")
                            )
                        ):
                            raise SourceAccessError(
                                f"OpenAPI отклонил авторизацию · HTTP {status}",
                                status,
                                temporary=False,
                            )
                        if method == "products" and status in (400, 422) and cycle:
                            raise RejectedSearch(status)
                        if (
                            not cycle
                            and method != "catalog"
                            and attempt == 0
                            and status in (429, 500, 502, 503, 504)
                        ):
                            delay = retry_delay(result.headers.get("Retry-After"))
                            if delay <= 30 and (not note or status != 429):
                                if not note:
                                    sleep(delay)
                                continue
                        raise SourceAccessError(
                            f"OpenAPI /v1/{method} вернул HTTP {status}",
                            status,
                            retry_after=retry_delay(result.headers.get("Retry-After")),
                        )
        except (httpx.TimeoutException, httpx.NetworkError):
            raise SourceAccessError("Ошибка соединения с OpenAPI", temporary=True) from None
        except httpx.RemoteProtocolError:
            # Сервер может закрыть соединение между страницами. Контекст уже
            # освобождён. Повтором того же offset управляет очередь, а не HTTP-клиент.
            raise SourceAccessError(
                "Прерван ответ OpenAPI (RemoteProtocolError)",
                temporary=bool(source.get("_vi_cycle")),
            ) from None
        except httpx.HTTPError as error:
            raise SourceAccessError(
                f"Ошибка защищённого соединения с OpenAPI ({type(error).__name__})"
            ) from None

    def search(
        self,
        source: dict,
        search: str,
        limit: int = 5,
        offset: int = 0,
        sort: str = "asc",
        order_by: str = "price",
    ) -> dict:
        region = profile(source["url"], source["config"])["region_id"]
        if (
            not 1 <= limit <= 40
            or offset < 0
            or not 0 < len(search.strip()) <= 240
            or sort not in ("asc", "desc")
            or order_by not in ("price", "popularity")
        ):
            raise ValueError("Недопустимые параметры поиска OpenAPI")
        params = {
            "search": search,
            "regionId": region,
            "limit": limit,
            "offset": offset,
            "sort": sort,
            "orderBy": order_by,
        }
        deadline = monotonic() + 90
        with self.response(source, "products", params=params) as r:
            payload = bytearray()
            for chunk in limited_chunks(r, 4_000_000):
                if monotonic() > deadline:
                    raise SourceAccessError("Превышено время поиска товара OpenAPI")
                payload.extend(chunk)
            before_decode = monotonic()
            try:
                body = json.loads(payload)
            except (UnicodeError, ValueError):
                raise SourceFormatError("OpenAPI вернул некорректный JSON товаров", 200) from None
            if "_vi_trace" in source:
                source["_vi_trace"]["decode_ms"] = round((monotonic() - before_decode) * 1000)
        if not isinstance(body, dict):
            raise SourceFormatError("Неизвестная структура ответа OpenAPI", 200)
        result = body.get("result", body)
        if not isinstance(result, dict) or result.get("regionId") != region:
            raise SourceFormatError("Регион ответа OpenAPI отличается от региона источника", 200)
        found = result.get("products")
        if (
            not isinstance(found, list)
            or len(found) > limit
            or not all(isinstance(p, dict) for p in found)
        ):
            raise SourceFormatError("OpenAPI вернул некорректный список товаров", 200)
        return {"regionId": region, "products": found}

    def quote(self, source: dict, sku: str) -> dict:
        result = self.search(source, sku, limit=40)
        exact = [p for p in result["products"] if str(p.get("sku")) == sku]
        if len(exact) != 1:
            raise SourceFormatError(f"Метод products не подтвердил точный SKU {sku}", 200)
        return exact[0]

    def download(self, source: dict, path: Path, previous: SourceDownload | None) -> SourceDownload:
        started = monotonic()
        try:
            with self.response(source, "catalog", validators=previous) as r:
                if r.status_code == 304:
                    return SourceDownload(previous.url, previous.etag, previous.last_modified, True)
                size = 0
                with path.open("wb") as output:
                    for chunk in limited_chunks(r, MAX_ZIP):
                        if monotonic() - started > 900:
                            raise SourceAccessError("Превышено время скачивания каталога OpenAPI")
                        output.write(chunk)
                        size += len(chunk)
                if (length := r.headers.get("content-length")) and length != str(size):
                    raise SourceFormatError("Архив OpenAPI скачан не полностью", 200)
                published = inspect_catalog(path)
                return SourceDownload(
                    str(r.url),
                    r.headers.get("etag"),
                    r.headers.get("last-modified"),
                    filename="catalog.xml.zip",
                    published_on=published,
                )
        except BaseException:
            path.unlink(missing_ok=True)
            raise
