# app/infrastructure/sources/disk_rows.py
"""Повторное чтение больших прайсов."""

import json
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryFile


class DiskRows:
    """Повторное последовательное чтение строк без удержания исходного каталога в памяти."""

    serialize = None

    def __init__(self, directory: Path) -> None:
        self.file = TemporaryFile(dir=directory, mode="w+b")

    def append(self, row: dict) -> None:
        self.file.write(
            json.dumps(
                row,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
                default=self.serialize,
            ).encode()
            + b"\n"
        )

    def __iter__(self) -> Iterator[dict]:
        self.file.seek(0)
        return (json.loads(line) for line in self.file)

    def close(self) -> None:
        self.file.close()
