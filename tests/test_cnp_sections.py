# tests/test_cnp_sections.py
"""Сверка структуры двух выпусков CNP и правила частичной доступности документов."""

from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.domain.cnp import RETAIL
from app.infrastructure.database.cnp_import import _check_sections
from app.infrastructure.sources.cnp.edition import _files, _normalize


def test_repartition_is_accepted_only_with_full_coverage():
    base = dict(sections={"ZW": 95, "Принадлежности для насосов SJ": 20}, product_rows=115)
    _check_sections(
        base,
        dict(
            sections={"ZW": 70, "ZWL": 108, "Принадлежности для насосов SJ": 20}, product_rows=198
        ),
    )
    for sections in ({"ZW": 0, "ZWL": 115}, {"ZW": 115}):
        with pytest.raises(SourceFormatError, match="опустел"):
            _check_sections(base, dict(sections=sections, product_rows=115))
    with pytest.raises(SourceFormatError, match="сократился"):
        _check_sections(base, dict(base, product_rows=114))


def test_shorter_bookmark_and_exact_decimal():
    terms = dict(sheet="Принадлежности для насосов", section="Принадлежности для насосов SJ")
    values = dict(
        name="Кабель",
        price_flags=dict(listed_price="numeric"),
        listed_price="1.000000000003",
        vat_mode="included",
    )
    row = dict(source_key="a", values=values, raw=dict(source_terms=terms))
    assert _normalize([row])["sections"] == {"Принадлежности для насосов SJ": 1}
    assert terms["original_usd"] == "1.000000000003" and terms["unconfirmed_price_unit"]


def test_missing_format_requires_verified_unmodified_pair(tmp_path):
    def item(data, fmt):
        key = sha256(data).hexdigest()
        (tmp_path / (key + "." + fmt)).write_bytes(data)
        return dict(sha256=key, size=len(data), url=fmt)

    old = dict(files={"pdf": item(b"file", "pdf"), "xlsx": item(b"sheet", "xlsx")})
    client = SimpleNamespace(directory=tmp_path, fetch=Mock(return_value=old["files"]["pdf"]))
    with pytest.raises(SourceAccessError):
        _files(client, RETAIL, {"pdf": "pdf"}, {})
    files, reason = _files(client, RETAIL, {"pdf": "pdf"}, old)
    assert reason.startswith("Неполная сверка") and files == old["files"]
    client.fetch.return_value = item(b"other", "pdf")
    with pytest.raises(SourceFormatError):
        _files(client, RETAIL, {"pdf": "pdf"}, old)
