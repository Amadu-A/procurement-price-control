# app/presentation/specification_pricing_api.py
"""Асинхронный API спецификаций и операторское управление товарным индексом."""

from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.domain.catalog import fingerprint
from app.infrastructure.storage import safe_name
from app.presentation.catalog_api import c
from app.presentation.security import actor, check

router = APIRouter(prefix="/api/v1/specification-pricing", tags=["Заполнение цен"])


class Options(BaseModel):
    articles: bool = True
    names: bool = True
    refresh: bool = True
    budget: bool = Field(default=False, exclude_if=lambda v: not v)
    organization_guid: UUID | None = None
    # Пустое новое поле сохраняет отпечаток запросов прежних клиентов.
    contract_guid: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    project_code: str | None = Field(default=None, max_length=120)
    comparison_currency: str = Field(default="RUB", pattern="^[A-Z]{3}$")
    tax_comparison_mode: Literal["estimate", "with_vat", "without_vat"] = "estimate"


def owner(request: Request):
    settings = c(request).settings
    key = request.headers.get("X-API-Key", "")
    for name, value in (
        ("extracting", settings.spec_extracting_key),
        ("mapper", settings.spec_mapper_key),
    ):
        if check(key, value.get_secret_value()):
            return name
    return actor(request, onec=True)


Params = Annotated[Options, Depends()]
Owner = Annotated[str, Depends(owner)]
Key = Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=160)]
Upload = Annotated[UploadFile, File()]


def view(job):
    return {
        "job_id": job["id"],
        "status": job["status"],
        "filename": job["filename"],
        "error": job["error"],
        "progress": {k: v for k, v in job["progress"].items() if k != "result_path"},
    }


async def submit(request, who, filename, body, params, key, *, preview=False):
    container = c(request)
    ident = uuid4()
    name = safe_name(filename)
    try:
        total = await container.spec_documents.prepare(ident, name, body)
    except (ValueError, TypeError) as error:
        raise HTTPException(422, str(error)) from None
    keep = False
    try:
        if preview:
            return {"filename": name, "total": total}
        options = params.model_dump(mode="json")
        signature = fingerprint([name, sha256(body).hexdigest(), options])
        actual = await container.spec_jobs.create(
            who, "spec_pricing", options, key, signature, ident=ident, filename=name, total=total
        )
        keep = actual == ident
        return {"job_id": actual, "total": total}
    finally:
        if not keep:
            await container.spec_documents.discard(ident)


async def body_file(request, file):
    maximum = c(request).settings.spec_max_bytes
    data = await file.read(maximum + 1)
    if len(data) > maximum:
        raise HTTPException(413, "Превышен размер спецификации")
    return data


@router.post("/preview")
async def preview(request: Request, who: Owner, file: Upload):
    return await submit(
        request, who, file.filename or "", await body_file(request, file), None, None, preview=True
    )


@router.post("", status_code=202)
async def upload(request: Request, who: Owner, file: Upload, params: Params, key: Key = None):
    """Принимает исходную книгу или JSON и ставит проверенную спецификацию в очередь."""
    return await submit(
        request, who, file.filename or "", await body_file(request, file), params, key
    )


@router.post(
    "/import-json",
    status_code=202,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["items"],
                        "properties": {
                            "file_name": {"type": "string"},
                            "items": {"type": "array", "items": {"type": "object"}},
                        },
                    }
                }
            },
        }
    },
)
async def import_json(request: Request, who: Owner, params: Params, key: Key = None):
    """Принимает исходный JSON Extracting или Mapper; реквизиты строки остаются в исходном контракте."""
    limit = c(request).settings.spec_max_bytes
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise HTTPException(413, "Превышен размер спецификации")
        data.extend(chunk)
    return await submit(request, who, "specification.json", bytes(data), params, key)


@router.get("/index")
async def index_status(request: Request, who: Owner):
    return await c(request).indexing.status()


@router.post("/index", status_code=202)
async def index_start(
    request: Request,
    mode: Literal["full", "sample"] = "full",
    limit: Annotated[int, Query(ge=1, le=10000)] = 10000,
    sample_id: Annotated[list[UUID] | None, Query(max_length=64)] = None,
    key: Key = None,
):
    who = actor(request)
    options = {"mode": mode, "limit": limit if mode == "sample" else None}
    if sample_id:
        if mode != "sample" or len(set(sample_id)) > limit:
            raise HTTPException(
                422, "Контрольные UUID допустимы только в пределах размера тестовой коллекции"
            )
        options["sample_ids"] = sorted({str(i) for i in sample_id})
    ident = await c(request).spec_jobs.create(
        who, "product_index", options, key, fingerprint(options)
    )
    return {"job_id": ident}


@router.get("/{job_id}")
async def status(request: Request, job_id: UUID, who: Owner):
    return view(await c(request).spec_jobs.get(job_id, who))


@router.post("/{job_id}/cancel")
async def cancel(request: Request, job_id: UUID, who: Owner):
    return view(await c(request).spec_jobs.cancel(job_id, who))


async def result(request, job_id, who, ext, stem="result"):
    container = c(request)
    job = await container.spec_jobs.get(job_id, who)
    if job["status"] != "succeeded":
        raise HTTPException(409, "Результат ещё не готов")
    path = (
        container.spec_documents.folder(job_id)
        / job["progress"]["result_path"]
        / (stem + "." + ext)
    )
    if not path.is_file() and stem == "characteristics" and path.with_name("result.json").is_file():
        raise HTTPException(404, "Для этого задания извлечённые характеристики не сохранялись")
    if not path.is_file():
        raise HTTPException(410, "Срок хранения результата истёк")
    return FileResponse(
        path,
        filename=Path(job["filename"]).stem + "_priced." + ext,
        media_type="application/json"
        if ext == "json"
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@router.get("/{job_id}/characteristics.json", response_class=FileResponse)
async def characteristics(request: Request, job_id: UUID, who: Owner):
    return await result(request, job_id, who, "json", "characteristics")


@router.get("/{job_id}/result.xlsx", response_class=FileResponse)
async def excel(request: Request, job_id: UUID, who: Owner):
    return await result(request, job_id, who, "xlsx")


@router.get("/{job_id}/result.json", response_class=FileResponse)
async def json_result(request: Request, job_id: UUID, who: Owner):
    return await result(request, job_id, who, "json")
