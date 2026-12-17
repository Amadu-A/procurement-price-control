# app/presentation/catalog_api.py
"""Маршруты каталога и загрузки файлов поставщиков."""

import asyncio
import hashlib
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.application.source_ports import SourceFormatError
from app.presentation.responses import (
    CatalogPage,
    ConnectionResult,
    JobResult,
    OfferResult,
    OfferVersion,
    OperationResult,
    PriceListResult,
    ProductResult,
    SourceResult,
    SupplierResult,
)
from app.presentation.schemas import (
    ConnectionCheck,
    JobAccepted,
    SourceCreate,
    SourceSettings,
    SupplierCreate,
    SupplierPatch,
)
from app.presentation.security import actor

router = APIRouter(prefix="/api/v1")
Idempotency = Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=200)]


def c(request: Request):
    return request.app.state.container


@router.get("/suppliers", response_model=list[SupplierResult])
async def get_suppliers(request: Request, q: str = Query("", max_length=240)) -> list[dict]:
    return await c(request).catalog.supplier_list(q)


@router.post("/suppliers", status_code=201, response_model=SupplierResult)
async def create_supplier(request: Request, body: SupplierCreate) -> dict:
    user = actor(request)
    container = c(request)
    if body.connection and not body.create_default_source:
        raise HTTPException(422, "Для настройки подключения включите основной источник")
    primary = (
        await container.connections.primary(
            None, body.connection.settings() if body.connection else {}
        )
        if body.create_default_source
        else None
    )
    return await container.catalog.change_supplier(
        body.model_dump(exclude={"connection", "create_default_source"}), user, primary=primary
    )


@router.patch("/suppliers/{supplier_id}", response_model=SupplierResult)
async def patch_supplier(request: Request, supplier_id: UUID, body: SupplierPatch) -> dict:
    user = actor(request)
    values = body.model_dump(exclude_unset=True, exclude={"connection"})
    if values.get("name", "") is None:
        raise HTTPException(422, "Название не может быть пустым")
    container = c(request)
    primary = (
        await container.connections.primary(supplier_id, body.connection.settings())
        if body.connection
        else None
    )
    if primary and not primary.source_id and not primary.values.get("url"):
        primary = None
    return await container.catalog.change_supplier(values, user, supplier_id, primary=primary)


@router.get("/suppliers/{supplier_id}/sources", response_model=list[SourceResult])
async def get_sources(request: Request, supplier_id: UUID) -> list[dict]:
    return await c(request).catalog.source_list(supplier_id)


@router.post("/suppliers/{supplier_id}/sources", status_code=201, response_model=SourceResult)
async def create_source(
    request: Request, supplier_id: UUID, body: SourceCreate, verify_connection: bool = False
) -> dict:
    user = actor(request)
    container = c(request)
    change = await container.connections.prepare(
        None, body.settings(exclude={"code"}), check=verify_connection
    )
    return await container.catalog.change_source(
        change, user, supplier_id=supplier_id, code=body.code
    )


@router.get("/sources/{source_id}/products")
async def find_vi_products(
    request: Request,
    source_id: UUID,
    search: str = Query(min_length=1, max_length=240),
    limit: int = Query(5, ge=1, le=40),
    offset: int = Query(0, ge=0),
    sort: Literal["asc", "desc"] = "asc",
    orderBy: Literal["price", "popularity"] = "price",
):
    actor(request)
    container = c(request)
    source = await container.catalog.get_source(source_id)
    if source["kind"] != "openapi" or not source["enabled"]:
        raise HTTPException(409, "Для источника не включён OpenAPI")
    if not search.strip():
        raise HTTPException(422, "Укажите строку поиска")
    try:
        return await asyncio.to_thread(
            container.vi.search, source, search, limit, offset, sort, orderBy
        )
    except SourceFormatError as exc:
        raise HTTPException(502, str(exc)) from None


@router.post("/sources/check", response_model=ConnectionResult)
async def check_connection(request: Request, body: ConnectionCheck):
    actor(request)
    return await c(request).connections.check(body.source_id, body.settings(exclude={"source_id"}))


@router.patch("/sources/{source_id}", response_model=SourceResult)
async def patch_source(
    request: Request, source_id: UUID, body: SourceSettings, verify_connection: bool = False
) -> dict:
    user = actor(request)
    container = c(request)
    current = await container.catalog.get_source(source_id)
    change = await container.connections.prepare(current, body.settings(), check=verify_connection)
    return await container.catalog.change_source(change, user, supplier_id=current["supplier_id"])


def job_link(ident: UUID) -> JobAccepted:
    return JobAccepted(id=ident, status_url=f"/api/v1/jobs/{ident}")


@router.post("/sources/{source_id}/refresh", status_code=202)
async def refresh(
    request: Request, source_id: UUID, idempotency_key: Idempotency = None
) -> JobAccepted:
    user = actor(request)
    return job_link(await c(request).jobs.enqueue(source_id, user, idempotency_key=idempotency_key))


async def save_upload(container, file: UploadFile, target: Path) -> str:
    size = 0
    sha256 = hashlib.sha256()
    with target.open("xb") as out:
        while chunk := await file.read(128 * 1024):
            size += len(chunk)
            if size > container.settings.upload_max_bytes:
                raise HTTPException(413, "Файл превышает допустимый размер")
            sha256.update(chunk)
            await asyncio.to_thread(out.write, chunk)
    if not size:
        raise HTTPException(422, "Пустой файл")
    return sha256.hexdigest()


@router.post("/price-lists/upload", status_code=202)
async def upload(
    request: Request,
    source_id: Annotated[UUID, Form()],
    file: Annotated[UploadFile, File()],
    idempotency_key: Idempotency = None,
) -> JobAccepted:
    user = actor(request)
    if not file.filename or not file.filename.lower().endswith(
        (".xlsx", ".xlsm", ".xls", ".csv", ".pdf", ".doc")
    ):
        raise HTTPException(422, "Выберите прайс XLSX, XLSM, XLS, CSV, PDF или DOC")
    from app.infrastructure.storage import safe_name

    ident = uuid4()
    container = c(request)
    target = container.storage.staging(ident)
    try:
        sha256 = await save_upload(container, file, target)
        accepted = await container.jobs.enqueue(
            source_id,
            user,
            job_id=ident,
            filename=safe_name(file.filename),
            request_sha256=sha256,
            idempotency_key=idempotency_key,
        )
        if accepted != ident:
            target.unlink(missing_ok=True)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return job_link(accepted)


class ReviewDecision(BaseModel):
    revision: UUID
    decision: Literal["same", "different", "defer"]
    selected: int | None = Field(default=None, ge=0)
    confirm_separation: bool = False


@router.post("/price-conflicts/{ident}/decision")
async def review_decision(ident: UUID, body: ReviewDecision, request: Request) -> dict:
    user = actor(request)
    if body.decision == "different" and not body.confirm_separation:
        raise HTTPException(409, "Подтвердите создание отдельной карточки")
    return await c(request).reviews.decide(ident, body.revision, body.decision, body.selected, user)


@router.get("/price-lists", response_model=list[PriceListResult])
async def snapshots(request: Request, source_id: UUID | None = None) -> list[dict]:
    return await c(request).catalog.snapshots(source_id)


@router.get("/price-lists/{price_id}/file")
async def price_file(request: Request, price_id: UUID) -> FileResponse:
    actor(request)
    container = c(request)
    info = await container.catalog.filespec(price_id)
    path = container.storage.path(info["path"])
    if not path.is_file():
        raise HTTPException(404, "Файл прайса не хранится")
    return FileResponse(path, filename=info["filename"], media_type="application/octet-stream")


@router.get("/jobs/{job_id}", response_model=JobResult)
async def get_job(request: Request, job_id: UUID) -> dict:
    return await c(request).jobs.get(job_id)


@router.get("/products", response_model=CatalogPage)
async def search(
    request: Request,
    q: str = Query("", max_length=240),
    supplier: UUID | None = None,
    maker: UUID | None = None,
    source: UUID | None = None,
    page: int = Query(1, ge=1, le=100000),
    size: int = Query(50, ge=1, le=100),
) -> dict:
    return await c(request).catalog.search(q.strip(), supplier, maker, source, page, size)


@router.get("/products/{product_id}", response_model=ProductResult)
async def get_product(request: Request, product_id: UUID) -> dict:
    return await c(request).catalog.product(product_id)


@router.get("/products/{product_id}/offers", response_model=list[OfferResult])
async def get_offers(request: Request, product_id: UUID) -> list[dict]:
    return await c(request).catalog.product_offers(product_id)


@router.post(
    "/sources/{source_id}/offers/{offer_id}/refresh-price",
    status_code=202,
    response_model=JobAccepted,
)
async def refresh_offer_price(
    request: Request, source_id: UUID, offer_id: UUID, idempotency_key: Idempotency = None
) -> JobAccepted:
    user = actor(request)
    return job_link(
        await c(request).jobs.enqueue(
            source_id, user, offer_id=offer_id, idempotency_key=idempotency_key
        )
    )


@router.get("/offers/{offer_id}/history", response_model=list[OfferVersion])
async def get_history(request: Request, offer_id: UUID) -> list[dict]:
    return await c(request).catalog.history(offer_id)


@router.get("/operations", response_model=list[OperationResult])
async def get_operations(request: Request) -> list[dict]:
    actor(request)
    return await c(request).catalog.journal()
