# app/infrastructure/sources/ridan/special.py
"""Отдельные профили Ридан — каждое вхождение до междокументной сверки."""

from pathlib import Path

from .special_commercial import commercial
from .special_common import Record
from .special_cottage import cottage
from .special_drives import drives
from .special_pdf import pdf


def parse(key: str, path: Path) -> Record:
    if key == "cottage":
        return cottage(path)
    if key in ("pumps", "rf"):
        return drives(path, key == "rf")
    if key == "commercial":
        return commercial(path)
    if key in ("ic", "kits", "floor_heat"):
        return pdf(key, path)
    raise ValueError(f"Неизвестная серия Ридан {key}")
