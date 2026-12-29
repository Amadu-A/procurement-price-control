# app/infrastructure/sources/ldrf_http.py
"""Однократное получение закрытого экспорта ЛД во временное хранилище проекта."""

import logging
import os
import re
import socket
from contextlib import ExitStack, contextmanager, suppress
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Timer, get_ident
from time import monotonic
from typing import BinaryIO

import httpx
from pydantic import SecretStr

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.domain.ldrf import FIELDS, URL
from app.infrastructure.sources import http

MAX_BYTES = 32 * 1024**3
MAX_SECONDS = 2700
_ESCAPE = re.compile(rb'\\u00([a-fA-F0-9]{2})|\\([/\\"])')


@contextmanager
def _private_request():
    """Скрываем даже отладочные HTTP-заголовки и произвольную фразу статуса в этом потоке."""
    ident = get_ident()

    def other_threads(record):
        return record.thread != ident

    with ExitStack() as stack:
        for name in ("httpx", "httpcore.http11", "httpcore.connection"):
            logger = logging.getLogger(name)
            logger.addFilter(other_threads)
            stack.callback(logger.removeFilter, other_threads)
        yield


def _check_time(deadline: float) -> None:
    if monotonic() >= deadline:
        raise httpx.ReadTimeout("Истекло время получения выгрузки ЛД")


def _interrupt(stream: socket.socket) -> None:
    # Таймаут read ограничивает только паузу между двумя порциями, не весь ответ.
    with suppress(OSError):
        stream.shutdown(socket.SHUT_RDWR)


def _length(response: httpx.Response, limit: int) -> int | None:
    if (
        response.headers.get("content-encoding", "identity").lower() != "identity"
        or "content-range" in response.headers
    ):
        raise SourceFormatError("ЛД вернул сжатый или частичный ответ", 200)
    length = response.headers.get("content-length")
    if length is None:
        return None
    if not re.fullmatch(r"[0-9]{1,18}", length) or not 0 < int(length) <= limit:
        raise SourceFormatError("Недопустимый размер ответа ЛД", 200)
    return int(length)


def _copy(
    response: httpx.Response, file: BinaryIO, key: bytes, limit: int, deadline: float
) -> tuple[str, int]:
    expected = _length(response, limit)
    digest, size = sha256(), 0
    # Оставляем запас даже для отражённого ключа в виде JSON-последовательностей \u00XX.
    overlap = max(16, 6 * len(key))
    tail = first = last = b""
    products = False
    for data in response.iter_bytes():
        _check_time(deadline)
        size += len(data)
        if size > limit:
            raise SourceFormatError("Превышен допустимый размер прайса ЛД", 200)
        window = tail + data
        probe = window
        if b"\\" in window:
            probe = _ESCAPE.sub(lambda m: m[2] if m[2] else bytes([int(m[1], 16)]), window)
        if key in window or key in probe:
            raise SourceFormatError("Ответ ЛД содержит защищённые данные", 200)
        products = products or b'"products"' in probe
        first = first or data.lstrip()[:1]
        last = data.rstrip()[-1:] or last
        digest.update(data)
        file.write(window[:-overlap])
        tail = window[-overlap:]
    _check_time(deadline)
    if expected is not None and size != expected:
        raise SourceFormatError("Не совпала длина ответа ЛД", 200)
    # Полная проверка JSON и строк products выполняется штатным потоковым парсером.
    if first != b"{" or last != b"}" or not products:
        raise SourceFormatError("ЛД не вернул целый JSON с товарами", 200)
    file.write(tail)
    file.flush()
    os.fsync(file.fileno())
    return digest.hexdigest(), size


def _download(key: bytes, directory: Path, limit: int, timeout: int) -> dict | SourceAccessError:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    start = monotonic()
    deadline = start + MAX_SECONDS
    with ExitStack() as cleanup:
        file = NamedTemporaryFile(dir=directory, suffix=".part", delete=False)
        temporary = Path(file.name)
        cleanup.callback(temporary.unlink, missing_ok=True)
        with (
            file,
            _private_request(),
            httpx.Client(
                transport=http.PinnedTransport(single_host=httpx.URL(URL).host),
                trust_env=False,
                follow_redirects=False,
                timeout=httpx.Timeout(timeout, connect=10, pool=10, write=15),
            ) as client,
            client.stream(
                "POST",
                URL,
                headers={
                    "Authorization": b"ApiKey " + key,
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Accept-Encoding": "identity",
                },
                json={"SELECT": FIELDS},
            ) as response,
            ExitStack() as transfer,
        ):
            status = response.status_code
            if status != 200:
                retry = response.headers.get("retry-after", "").strip()
                delay = http.retry_delay(retry) if retry else (60 if status == 429 else 0)
                return SourceAccessError(
                    f"ЛД отклонил выгрузку · HTTP {status}",
                    status,
                    temporary=False,
                    retry_after=delay,
                )
            _check_time(deadline)
            stream = response.extensions.get("network_stream")
            if stream and (sock := stream.get_extra_info("socket")):
                timer = Timer(deadline - monotonic(), _interrupt, args=(sock,))
                timer.daemon = True
                timer.start()
                transfer.callback(timer.cancel)
            checksum, size = _copy(response, file, key, limit, deadline)
        _check_time(deadline)
        temporary.replace(directory / f"{checksum}.json")
    return dict(
        sha256=checksum,
        size=size,
        http=200,
        seconds=round(monotonic() - start, 3),
        end=datetime.now(UTC).isoformat(),
    )


def fetch(token: SecretStr | None, directory: Path, *, max_bytes: int, read_timeout: int) -> dict:
    """Одно обращение без повторов. В вызывающий код не передаются объекты HTTP и их ошибки."""
    if not token or not re.fullmatch(r"[!-~]{1,8192}", token.get_secret_value()):
        raise SourceAccessError("Для ЛД не настроен действительный ключ доступа", temporary=False)
    if max_bytes <= 0 or read_timeout <= 0:
        raise SourceAccessError("Некорректные лимиты получения прайса ЛД", temporary=False)
    try:
        result = _download(
            token.get_secret_value().encode("ascii"),
            directory,
            min(MAX_BYTES, max_bytes),
            min(330, read_timeout),
        )
    except SourceFormatError as error:
        result = SourceFormatError(str(error), error.http_status)
    except httpx.TimeoutException:
        result = SourceAccessError("Истекло время ожидания выгрузки ЛД", temporary=False)
    except httpx.RemoteProtocolError:
        result = SourceFormatError("ЛД прервал передачу выгрузки")
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError):
        result = SourceAccessError("Не удалось получить или сохранить прайс ЛД", temporary=False)
    if isinstance(result, Exception):
        raise result
    return result
