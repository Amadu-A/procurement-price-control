# app/infrastructure/sources/auth/gate.py
"""Межпроцессная блокировка входа API и воркера в рамках хранилища проекта."""

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from time import time
from urllib.parse import urlsplit

from app.application.source_ports import SourceAccessError


class LoginGate:
    """Хранит только время отправки логина. Закрытие дескриптора освобождает замок."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    @contextmanager
    def session(self, url: str) -> Iterator[Callable[[], None]]:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        name = sha256(urlsplit(url).hostname.encode()).hexdigest()
        path = self.directory / name
        with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), "r+b") as stream:
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise SourceAccessError("Уже выполняется вход в кабинет поставщика") from None

            def before_submit() -> None:
                stream.seek(0)
                stat = os.fstat(stream.fileno())
                if stat.st_size and time() - stat.st_mtime < 60:
                    raise SourceAccessError(
                        "Недавно уже отправлялся запрос входа. Повторите через минуту"
                    )
                stream.seek(0)
                stream.write(b"1")
                stream.truncate()
                stream.flush()

            yield before_submit
            stream.seek(0)
            stream.truncate()
