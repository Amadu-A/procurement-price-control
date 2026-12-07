# app/infrastructure/storage.py
"""Пути хранилища проекта, контрольные суммы и атомарная смена имени файла."""

import hashlib
import os
import re
from pathlib import Path
from uuid import UUID


def safe_name(value: str) -> str:
    base = value.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = re.sub(r"[^\w. -]", "_", base).strip(" .")
    return cleaned[-180:] or "price.xlsx"


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class Storage:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def path(self, relative: str) -> Path:
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("Некорректный путь файла")
        return path

    def staging(self, job_id: UUID) -> Path:
        path = self.path(f"staging/{job_id}.xlsx")
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def keep(
        self,
        staged: Path,
        source: UUID,
        sha: str,
        day: str,
        *,
        extension: str = "xlsx",
        previous_path: str | None = None,
    ) -> str:
        relative = previous_path or f"sources/{source}/catalog_{day}_{sha[:20]}.{extension}"
        final = self.path(relative)
        final.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(staged, final)
        except FileExistsError:
            if digest(final) != sha:
                raise ValueError("Контрольная сумма файла хранилища не совпадает") from None
        return relative
