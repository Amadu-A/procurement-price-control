# app/presentation/business_api.py
"""Соглашения, сопоставление, расчёты и обмен с 1С."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import Field, ValidationError, model_validator

from app.presentation.catalog_api import c, save_upload
from app.presentation.responses import (
    AcknowledgementResult,
    AgreementResult,
    HistoryImportResult,
    MapperJobResult,
    MapperResults,
    MapperSearchResult,
    MatchResult,
    ObjectResult,
    PlansResult,
    PreviewResult,
    ReviewResult,
    RevisionResult,
    SessionResult,
)
from app.presentation.schemas import (
    Acknowledge,
    AgreementInput,
    AllocationInput,
    Comparison,
    Confirm,
    Currency,
    Input,
    JobAccepted,
    Label,
    MappingInput,
    Need,
    Nonnegative,
    Quantity,
)
from app.presentation.security import actor

router = APIRouter(prefix="/api/v1")


@router.get("/agreements", response_model=list[AgreementResult])
async def agreements(request: Request, supplier_id: UUID | None = None) -> list[dict]:
    return await c(request).agreements.list_current(supplier_id)


@router.post("/agreements", status_code=201, response_model=RevisionResult)
async def add_agreement(request: Request, body: AgreementInput) -> dict:
    user = actor(request)
    values = body.model_dump()
    rules = values.pop("rules")
    return await c(request).agreements.write(values, rules, user)


@router.patch("/agreements/{ident}", response_model=RevisionResult)
async def edit_agreement(request: Request, ident: UUID, body: AgreementInput) -> dict:
    user = actor(request)
    values = body.model_dump()
    rules = values.pop("rules")
    return await c(request).agreements.write(values, rules, user, ident)


@router.post("/agreements/import", status_code=201, response_model=RevisionResult)
async def import_agreement(
    request: Request,
    metadata: Annotated[str, Form()],
    file: Annotated[UploadFile, File()],
    agreement_id: Annotated[UUID | None, Form()] = None,
) -> dict:
    from app.infrastructure.storage import safe_name

    user = actor(request)
    try:
        body = AgreementInput.model_validate_json(metadata)
    except ValidationError as error:
        raise HTTPException(422, "Некорректная структура условий соглашения") from error
    settings = c(request)
    filename = safe_name(file.filename or "document")
    relative = f"agreements/{body.supplier_id}/{uuid4()}/{filename}"
    target = settings.storage.path(relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        sha256 = await save_upload(settings, file, target)
        values = body.model_dump()
        rules = values.pop("rules")
        values.update(file_path=relative, file_sha256=sha256)
        return await settings.agreements.write(values, rules, user, agreement_id)
    except BaseException:
        target.unlink(missing_ok=True)
        raise


@router.get("/agreements/{ident}/document")
async def download_agreement(request: Request, ident: UUID) -> FileResponse:
    actor(request)
    path = c(request).storage.path(await c(request).agreements.file(ident))
    return FileResponse(path, filename=path.name, media_type="application/octet-stream")


@router.get("/mapper/catalog", response_model=MapperSearchResult)
async def mapper_search(request: Request, q: str = Query(min_length=1, max_length=240)) -> dict:
    actor(request, onec=True)
    return await c(request).mapper.search(q)


@router.post("/product-mappings", status_code=201, response_model=ObjectResult)
async def confirm_mapping(request: Request, body: MappingInput) -> dict:
    user = actor(request, onec=True)
    return await c(request).procurement.confirm_mapping(body.model_dump(), user)


@router.post("/procurements", status_code=201, response_model=SessionResult)
async def create_need(request: Request, body: Need) -> dict:
    user = actor(request, onec=True)
    return await c(request).procurement.create(body.model_dump(), user)


@router.post("/procurements/{ident}/match", response_model=MatchResult)
async def match_need(request: Request, ident: UUID) -> dict:
    user = actor(request, onec=True)
    return await c(request).procurement.match(ident, user)


@router.post("/procurements/{ident}/mapper", status_code=202, response_model=JobAccepted)
async def submit_mapper(request: Request, ident: UUID) -> dict:
    actor(request, onec=True)
    mapper_id = await c(request).mapper_matching.submit(ident)
    return {"id": mapper_id, "status_url": f"/api/v1/procurements/{ident}/mapper/{mapper_id}"}


@router.get("/procurements/{ident}/mapper/{mapper_id}", response_model=MapperJobResult)
async def mapper_status(request: Request, ident: UUID, mapper_id: UUID) -> dict:
    actor(request, onec=True)
    return await c(request).mapper_matching.status(ident, mapper_id)


@router.get("/procurements/{ident}/mapper/{mapper_id}/result", response_model=MapperResults)
async def mapper_result(
    request: Request,
    ident: UUID,
    mapper_id: UUID,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
) -> dict:
    actor(request, onec=True)
    return await c(request).mapper_matching.results(ident, mapper_id, offset, limit)


@router.put("/procurements/{ident}/allocations", response_model=RevisionResult)
async def set_allocations(request: Request, ident: UUID, body: AllocationInput) -> dict:
    user = actor(request, onec=True)
    return await c(request).procurement.allocate(
        ident, body.revision, [x.model_dump() for x in body.items], user
    )


@router.post("/procurements/{ident}/preview", response_model=PreviewResult)
async def preview_need(request: Request, ident: UUID, body: Comparison) -> dict:
    user = actor(request, onec=True)
    """Возвращает подтверждаемый расчёт партии без создания заказа.

    В каждой строке plans[].lines[] поля allocated_quantity, purchase_quantity и
    excess_quantity выражены в unit_code. Для заказа у поставщика используйте
    supplier_quantity и supplier_unit. Содержимое единицы — pack_size в pack_content_unit.
    Исходный тариф — source_price за source_price_quantity, исходная единица — price_unit.
    В conversion указаны tariff_quantity, tariff_unit и число ценовых баз price_bases.
    unit_price — стоимость единицы покрытия. goods_total не включает доставку.
    При недоказанном пересчёте суммы равны null. Причины перечислены в missing.
    """
    return await c(request).procurement.preview(
        ident, body.revision, body.model_dump(mode="json", exclude={"revision"}), user
    )


@router.post("/procurements/{ident}/confirm", response_model=PlansResult)
async def confirm_need(request: Request, ident: UUID, body: Confirm) -> dict:
    user = actor(request, onec=True)
    """Проверяет хеш, партии, подтверждение излишка и условия заново. При расхождении возвращает 409."""
    return await c(request).procurement.confirm(ident, body.revision, body.preview_hash, user)


@router.get("/procurements/{ident}/order-plans", response_model=PlansResult)
async def procurements(request: Request, ident: UUID) -> dict:
    actor(request, onec=True)
    """Строки плана сохраняют единицы и суммы из подтверждённого preview. Старые снимки не дополняются."""
    return await c(request).procurement.plans_for(ident)


@router.post("/order-plans/{ident}/acknowledge", response_model=AcknowledgementResult)
async def acknowledge(request: Request, ident: UUID, body: Acknowledge) -> dict:
    user = actor(request, onec=True)
    return await c(request).procurement.acknowledge(ident, body.model_dump(), user)


class PurchaseLine(Input):
    external_id: Label
    supplier_id: UUID
    offer_id: UUID
    onec_guid: UUID
    characteristic_guid: UUID | None = None
    purchased_at: datetime
    price_with_vat: Nonnegative | None = None
    price_without_vat: Nonnegative | None = None
    vat_rate: Nonnegative | None = None
    currency: Currency
    price_unit: Label
    price_quantity: Quantity
    organization_guid: UUID
    contract_guid: UUID | None = None

    @model_validator(mode="after")
    def terms_valid(self):
        if self.price_with_vat is None and self.price_without_vat is None:
            raise ValueError("Нужна подтверждённая цена закупки")
        if self.purchased_at.tzinfo is None or self.purchased_at.utcoffset() is None:
            raise ValueError("Дата закупки должна содержать часовой пояс")
        return self


class HistoryInput(Input):
    items: list[PurchaseLine] = Field(min_length=1, max_length=200)


class ReviewLine(Input):
    external_line_id: Label
    offer_id: UUID
    old_price: Nonnegative
    price_basis: Literal["price_with_vat", "price_without_vat"]
    price_unit: Label
    price_quantity: Quantity
    currency: Currency
    payment_terms: Label
    delivery_terms: Label


class ReviewInput(Input):
    external_order_guid: UUID
    supplier_id: UUID
    organization_guid: UUID
    contract_guid: UUID | None = None
    project_code: str | None = None
    lines: list[ReviewLine] = Field(min_length=1, max_length=300)


class ReviewConfirm(Input):
    hash: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.post("/purchase-history/import", response_model=HistoryImportResult)
async def purchase_history(
    request: Request,
    body: HistoryInput,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=200),
) -> dict:
    user = actor(request, onec=True)
    return await c(request).onec.history(
        [line.model_dump() for line in body.items], idempotency_key, user
    )


@router.post("/orders/price-review", response_model=ReviewResult)
async def review(request: Request, body: ReviewInput) -> dict:
    user = actor(request, onec=True)
    return await c(request).onec.review(body.model_dump(), user)


@router.post("/orders/price-review/{ident}/confirm", response_model=ReviewResult)
async def confirm_review(request: Request, ident: UUID, body: ReviewConfirm) -> dict:
    user = actor(request, onec=True)
    return await c(request).onec.confirm_review(ident, body.hash, user)
