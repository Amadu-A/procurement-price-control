# app/domain/zenon_facts.py
"""Совместимость с ранее созданными планами и импортами."""

from app.domain.catalog_characteristics_extractor import extract as zenon_facts
from app.domain.catalog_dimensions import title_requirements

PROFILE_VERSION = 1
__all__ = ["PROFILE_VERSION", "title_requirements", "zenon_facts"]
