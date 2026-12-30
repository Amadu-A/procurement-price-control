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
    model_config = ConfigDict(extra="ignore")

    slug: str
    name: str
    legal_name: str | None = None
    inn: str | None = None
    kpp: str | None = None
    onec_guid: UUID | None = None
    website_url: str | None = None
    email: str | None = None
    phone: str | None = None
    contact_name: str | None = None
    notes: str | None = None
    archived_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    offer_count: int | None = None
    agreement_count: int | None = None
    online: bool | None = None
    files: list[dict] | None = None


class SourceResult(ObjectResult):
    model_config = ConfigDict(extra="ignore")

    supplier_id: UUID
    code: str
    name: str
    enabled: bool
    kind: Literal["xlsx", "web", "openapi"]
    adapter: str
    url: str | None = None
    full_catalog: bool
    config: dict
    revision: int
    last_attempt_at: datetime | None = None
    last_checked_at: datetime | None = None
    last_error: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    auth_required: bool = False
    password_saved: bool = False
    connection_checked_at: datetime | None = None
    connection_http_status: int | None = None
    connection_ok: bool | None = None
    connection_error: str | None = None
    refresh_interval_hours: int = 0
    refresh_time: str = "03:00"
    refresh_weekday: int = 0
    accepted_at: datetime | None = None
    next_refresh_at: datetime | None = None
    kipa: dict | None = None


class ConnectionResult(BaseModel):
    ok: bool
    http_status: int | None
    error: str | None
    checked_at: datetime
    filename: str | None = None
    published_on: date | None = None
    kipa: dict | None = None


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
    status: Literal["queued", "running", "succeeded", "failed", "cancelled"]
    progress: dict
    error: str | None
    created_at: datetime
    finished_at: datetime | None


class ProductResult(ObjectResult):
    name: str
    mpn: str | None
    unit: str | None


class CatalogItem(ProductResult):
    brand: str | None = None
    articles: list[str]
    display_prices: list[dict]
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
    product_url: str | None = None
    raw_item_code: str | None = None
    raw_available_quantity: str | None = None
    raw_lead_time_days: str | None = None
    price_region: str | None = None
    product_id: UUID
    supplier_id: UUID
    supplier_name: str
    source_id: UUID
    source_name: str
    terms_retail_price: Decimal | None
    terms_wholesale_price: Decimal | None
    terms_listed_price: Decimal | None
    quote: dict
    price_date: date | None
    terms_price_with_vat: Decimal | None
    terms_price_without_vat: Decimal | None
    is_available_in_source: bool
    under_review: bool = False


class OfferVersion(ObjectResult):
    offer_id: UUID
    source_type: str
    price_with_vat: Decimal | None
    price_without_vat: Decimal | None
    retail_price: Decimal | None
    wholesale_price: Decimal | None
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
