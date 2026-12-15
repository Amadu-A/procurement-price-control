# tests/supplier_books.py
"""Закрытые оригиналы остаются вне Git. Локальные и серверные тесты используют один путь."""

from pathlib import Path

import pytest


def original(parser, settings, filename, currency=None):
    path = Path("examples") / filename
    if not path.is_file():
        pytest.skip("Оригинал поставщика не предоставлен")
    return parser(settings).parse_configured(
        path, {"original_filename": filename, "commercial": {"currency": currency}}, lambda *_: None
    )


def facts(row):
    return {f["name"]: f["value"] for f in row["raw"]["param"]}
