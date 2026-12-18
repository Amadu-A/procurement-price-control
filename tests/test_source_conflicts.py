# tests/test_source_conflicts.py
"""Смена товара и приоритет полных кодов внутри версии."""

from uuid import uuid4

import pytest

from app.domain.source_conflicts import distinct_size
from app.infrastructure.database.source_conflicts import read_incoming


@pytest.mark.parametrize(
    "a,b,changed",
    [
        ("Болт М20×80", "Болт M20x100", True),
        ("Болт М20×80", "Болт М20 х 80,0 усиленный", False),
        ("Болт М20", "Болт М20×100", False),
    ],
)
def test_execution(a, b, changed):
    assert distinct_size(a, b) is changed


def test_last_valid_duplicate_preserves_tariff_variants():
    def row(label, primary, **extra):
        return dict(
            source_key="00-1", primary=primary, raw={"name": label}, values={"name": label}, **extra
        )

    book = [row("А", True), row("Б", False, duplicate_conflict=True), row("В", False)]
    book[2]["values"]["price_flags"] = {"listed_price": "invalid"}
    source = {"id": uuid4()}
    incoming, resolved = read_incoming(source, book, {})
    assert [r["primary"] for r in resolved] == [False, True, False]
    assert [r["primary"] for r in book] == [True, False, False]
    assert incoming[0][0] == (source["id"], "00-1") and incoming[0][1]["name"] == "Б"
    book[1].pop("duplicate_conflict")
    _, resolved = read_incoming(source, book, {})
    assert [r["primary"] for r in resolved] == [True, False, False]
    book[0]["raw"]["available"] = "false"
    book[1]["check_duplicate"] = True
    _, resolved = read_incoming(dict(source, kind="openapi"), book, {})
    assert list(resolved)[0]["values"]["is_available_in_source"] is False
