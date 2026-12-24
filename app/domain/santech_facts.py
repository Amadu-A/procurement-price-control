# app/domain/santech_facts.py
"""Совместимость с ранее сохранёнными заданиями и инструментами проверки."""

from app.domain.catalog_characteristics_extractor import (
    PROMPT_VERSION as SUPPLIER_PROMPT_VERSION,
)
from app.domain.catalog_characteristics_extractor import (
    VALIDATION_VERSION as SUPPLIER_VALIDATION_VERSION,
)
from app.domain.catalog_characteristics_extractor import (
    extract as reconcile,
)
from app.domain.catalog_validation import _foreign_fragment, validate_supplier_row

__all__ = [
    "_foreign_fragment",
    "validate_supplier_row",
    "reconcile",
    "SUPPLIER_VALIDATION_VERSION",
    "SUPPLIER_PROMPT_VERSION",
]
