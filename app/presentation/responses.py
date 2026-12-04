# app/presentation/responses.py
"""Выходные контракты каталога и основных операций API."""

from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class Result(BaseModel):
    model_config = ConfigDict(extra="allow")


class ObjectResult(Result):
    id: UUID


class RevisionResult(ObjectResult):
    revision: int


class SupplierResult(ObjectResult):
    slug: str
    name: str
    onec_guid: UUID | None = None


class SourceResult(ObjectResult):
    supplier_id: UUID
    code: str
    name: str
    enabled: bool
    kind: Literal["xlsx", "web"]


class PriceListResult(ObjectResult):
    source_id: UUID
    filename: str
    sha256: str
    price_date: date | None
    received_at: datetime
    accepted_at: datetime
    origin: Literal["website", "manual", "archive"]
    retained: bool
    is_current: bool


class JobResult(ObjectResult):
    source_id: UUID
    status: Literal["queued", "running", "succeeded", "failed"]
    progress: dict
    error: str | None
    created_at: datetime
    finished_at: datetime | None


class ProductResult(ObjectResult):
    name: str
    mpn: str | None
    unit: str | None


class CatalogItem(ProductResult):
    article: str | None
    supplier_count: int
    price_from: Decimal | None
    currency: str | None
    on_request: bool


class CatalogPage(Result):
    items: list[CatalogItem]
    total: int
    size: int
    page: int


class OfferResult(ObjectResult):
    product_id: UUID
    supplier_id: UUID
    supplier_name: str
    source_id: UUID
    source_name: str
    terms_price_with_vat: Decimal | None
    terms_price_without_vat: Decimal | None
    is_available_in_source: bool


class OfferVersion(ObjectResult):
    offer_id: UUID
    source_type: str
    price_with_vat: Decimal | None
    price_without_vat: Decimal | None
    listed_price: Decimal | None
    currency: str | None
    created_at: datetime


class AgreementResult(RevisionResult):
    supplier_id: UUID
    name: str
    active: bool
    rules: list[dict]


class MatchResult(RevisionResult):
    items: list[dict]


class SessionResult(RevisionResult):
    external_need_id: str
    external_revision: str
    status: Literal["draft", "previewed", "confirmed", "completed"]


class PreviewResult(Result):
    revision: int
    hash: str
    plans: list[dict]


class PlanResult(ObjectResult):
    supplier_id: UUID
    status: Literal["prepared", "confirmed", "acknowledged", "failed"]
    idempotency_key: str
    snapshot: dict
    lines: list[dict]


class PlansResult(ObjectResult):
    plans: list[PlanResult]


class AcknowledgementResult(ObjectResult):
    status: Literal["acknowledged"]


class MapperSearchResult(Result):
    status: Literal["disabled", "available"]
    items: list[dict]


class MapperJobResult(Result):
    job_id: UUID
    status: str


class MapperResults(MapperJobResult):
    items: list[dict]
    offset: int


class HistoryImportResult(ObjectResult):
    saved: int | None = None
    duplicate: bool


class ReviewResult(ObjectResult):
    supplier_id: UUID
    external_order_guid: UUID
    lines: list[dict]


class OperationResult(Result):
    id: int
    action: str
    actor: str
    result: str
    details: dict
    created_at: datetime
