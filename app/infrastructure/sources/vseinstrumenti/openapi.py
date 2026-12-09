# app/infrastructure/sources/vseinstrumenti/openapi.py
"""Два метода чтения корпоративного OpenAPI с проверкой TLS и ограничением запросов."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import BoundedSemaphore, Lock
from time import monotonic, sleep

import httpx
from pydantic import SecretStr

from app.application.source_ports import SourceAccessError, SourceDownload, SourceFormatError
from app.application.vi_openapi import profile
from app.infrastructure.sources.http import PinnedTransport, limited_chunks
from app.infrastructure.sources.vseinstrumenti.catalog_parser import MAX_ZIP, inspect_catalog


class OpenAPI:
    def __init__(self, token: SecretStr, timeout: int, transport=PinnedTransport) -> None:
        self.token = token
        self.timeout = timeout
        self.transport = transport
        self.lock = Lock()
        self.slots = BoundedSemaphore(2)
        self.next_request = 0.0

    def throttle(self) -> None:
        # В API и воркере по одному клиенту, каждый делает до 30 запросов в минуту.
        with self.lock:
            wait = self.next_request - monotonic()
            if wait > 0:
                sleep(wait)
            self.next_request = monotonic() + 2.05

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
            with (
                self.slots,
                httpx.Client(
                    transport=self.transport(),
                    trust_env=False,
                    follow_redirects=False,
                    timeout=self.timeout,
                ) as client,
            ):
                for attempt in range(2):
                    self.throttle()
                    with client.stream("GET", url, params=params, headers=headers) as result:
                        status = result.status_code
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
                                f"OpenAPI отклонил авторизацию · HTTP {status}", status
                            )
                        if attempt == 0 and status in (429, 502, 503, 504):
                            delay = retry_delay(result.headers.get("Retry-After"))
                            if delay <= 30:
                                sleep(delay)
                                continue
                        raise SourceAccessError(
                            f"OpenAPI /v1/{method} вернул HTTP {status}", status
                        )
        except httpx.HTTPError:
            raise SourceAccessError("Ошибка защищённого соединения с OpenAPI") from None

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
            try:
                body = json.loads(payload)
            except (UnicodeError, ValueError):
                raise SourceFormatError("OpenAPI вернул некорректный JSON товаров", 200) from None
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

    def quotes(self, source: dict) -> dict:
        quotes = {}
        for sku in profile(source["url"], source["config"])["quote_skus"]:
            found = self.search(source, sku, limit=40)["products"]
            exact = [p for p in found if str(p.get("sku")) == sku]
            if len(exact) != 1:
                raise SourceFormatError(f"Метод products не подтвердил точный SKU {sku}", 200)
            quotes[sku] = exact[0]
        return quotes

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


def retry_delay(value: str | None) -> float:
    if not value:
        return 1.0
    if value.isascii() and value.isdecimal():
        return float(value[:10])
    try:
        return max(0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return 1.0
