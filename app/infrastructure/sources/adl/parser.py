# app/infrastructure/sources/adl/parser.py
"""Единая локальная точка разбора оригиналов АДЛ и выгрузки строк в JSONL."""

import argparse
import json
from collections.abc import Iterator
from pathlib import Path

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.adl.excel import excel
from app.infrastructure.sources.adl.pdf import promos
from app.infrastructure.sources.price_formats import file_format
from app.settings import Settings


def parse(
    path: Path | str, settings: Settings | None = None, *, format: str | None = None
) -> Iterator[dict]:
    """Проверяет сигнатуру и разбирает только локальный файл, без курсов и сети."""
    path = Path(path)
    try:
        if settings and path.stat().st_size > settings.upload_max_bytes:
            raise SourceFormatError("Превышен размер файла АДЛ")
        suffix = (format or path.suffix).lower().lstrip(".")
        actual = file_format(path)
        if actual not in {"xlsx", "pdf"} or suffix and actual != suffix:
            raise SourceFormatError("Подпись файла АДЛ не соответствует формату")
        parser = excel if actual == "xlsx" else promos
        count = 0
        for row in parser(path, settings):
            count += 1
            if settings and count > settings.upload_max_rows:
                raise SourceFormatError("Превышен лимит строк АДЛ")
            yield {"file": path.name, **row}
        if not count:
            raise SourceFormatError("Нет товаров АДЛ")
    except SourceFormatError:
        raise
    except Exception as exc:
        raise SourceFormatError("Не удалось прочитать оригинал АДЛ") from exc


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description="АДЛ. Диагностический разбор в JSONL")
    cli.add_argument("files", nargs="+", type=Path)
    for target in cli.parse_args().files:
        files = sorted(target.iterdir()) if target.is_dir() else [target]
        for file in files:
            if file.suffix.lower() in (".xlsx", ".pdf"):
                for record in parse(file):
                    print(json.dumps(record, default=str, ensure_ascii=False))
