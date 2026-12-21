# tests/test_audit_verification.py
"""Сверка номиналов в исходных названиях независимо от итоговой карточки."""

import json

from app.infrastructure.database.matching_audit.verify import explicit


def test_literal_conflict_is_required_in_both_source_names():
    field = "Условный проход"

    def source(title, value):
        return dict(
            original_name=title,
            evidence=json.dumps(dict(values=[["name", title, field, value, ""]])),
        )

    first = source("Кран DN015", "15")
    assert explicit([first, source("Кран Ду25", "25")], field)
    for title in (
        "Кран Ду25-40",
        "Кран DN25/15",
        "Кран DN25 и DN15",
        "Кран Ду20",
        "Для DN25",
        "до DN25",
        "Кран",
    ):
        assert not explicit([first, source(title, "25")], field)
