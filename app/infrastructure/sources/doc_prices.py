# app/infrastructure/sources/doc_prices.py
"""Ограниченное извлечение таблиц и текста из оригинального Word DOC."""

from pathlib import Path
from shutil import which
from subprocess import DEVNULL, PIPE, Popen
from threading import Event, Timer

from app.application.source_ports import SourceFormatError


def extract_text(path: Path, *, timeout: int, max_bytes: int) -> str:
    """Читает вывод antiword до предела, завершая процесс и при зависании без вывода."""
    reader = which("antiword")
    if not reader:
        raise SourceFormatError("Для чтения Word DOC требуется системная утилита antiword")
    with Popen(
        [reader, "-m", "UTF-8.txt", "-w", "0", str(path.resolve())],
        stdin=DEVNULL,
        stdout=PIPE,
        stderr=DEVNULL,
    ) as process:
        expired = Event()

        def stop() -> None:
            expired.set()
            process.kill()

        timer = Timer(timeout, stop)
        timer.start()
        try:
            assert process.stdout is not None
            output = process.stdout.read(max_bytes + 1)
            if len(output) > max_bytes:
                raise SourceFormatError("Извлечённый текст DOC превышает допустимый размер")
            code = process.wait()
            if expired.is_set():
                raise SourceFormatError("Превышено время чтения Word DOC")
            if code:
                raise SourceFormatError("Утилита antiword не смогла прочитать Word DOC")
            try:
                return output.decode("utf-8")
            except UnicodeError as error:
                raise SourceFormatError("Ошибка кодировки извлечённого текста DOC") from error
        finally:
            timer.cancel()
            if process.poll() is None:
                process.kill()
            timer.join()
