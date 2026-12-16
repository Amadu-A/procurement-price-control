# app/presentation/specification_pricing_api.py
"""Асинхронный API спецификаций и операторское управление товарным индексом."""

from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.application.specification_review import ReviewError, validate_job
from app.domain.catalog import fingerprint
from app.domain.specification_review import InvalidSelection
from app.infrastructure.storage import safe_name
from app.presentation.catalog_api import c
from app.presentation.security import actor, check

router = APIRouter(prefix="/api/v1/specification-pricing", tags=["Заполнение цен"])


class Options(BaseModel):
    articles: bool = True
    names: bool = True
    refresh: bool = True
    budget: bool = Field(default=False, exclude_if=lambda v: not v)
    web: bool = Field(default=False, exclude_if=lambda v: not v)
    web_mode: Literal["missing", "unconfirmed", "all"] = Field(
        default="missing", exclude_if=lambda v: v == "missing"
    )
    web_region: str | None = Field(
        default=None, max_length=100, exclude_if=lambda v: not v, pattern=r"^[\w .,-]+$"
    )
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
        if options.get("web") and not container.settings.spec_web_enabled:
            raise HTTPException(422, "Поиск в интернете отключён")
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


class Approval(BaseModel):
    """Клиент указывает ревизию и при необходимости подтверждает известный набор изменений."""

    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0, strict=True)
    confirmation: str | None = Field(None, pattern="^[0-9a-f]{64}$")


class FinalApproval(Approval):
    keep_suggested: bool = Field(default=False, exclude_if=lambda v: not v)
    finish_web: bool = Field(default=False, exclude_if=lambda v: not v)


class Internet(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0, strict=True)
    action: Literal["start", "cancel"]
    row_id: str | None = Field(None, pattern="^(0|[1-9][0-9]{0,5})$")
    mode: Literal["missing", "unconfirmed", "all"] = "missing"
    region: str | None = Field(default=None, max_length=100, pattern=r"^[\w .,-]+$")


class Selection(Approval):
    """Запрос не принимает коммерческие значения или признаки допуска к заказу."""

    row_id: str = Field(pattern="^(0|[1-9][0-9]{0,5})$")
    action: Literal["select", "clear", "reset"]
    offer_id: UUID | None = None

    @model_validator(mode="after")
    def consistent(self):
        """Запрещает неоднозначные сочетания действия и предложения."""
        if (self.action == "select") != (self.offer_id is not None):
            raise ValueError("Укажите предложение только для действия select")
        return self


def problem(error: ReviewError) -> JSONResponse:
    """Отдаёт машинную причину и снимок для разрешения конфликта вкладок."""
    return JSONResponse(
        {"detail": str(error), "code": error.code, **error.data},
        status_code=410 if error.code == "expired" else 409,
    )


async def handle(operation):
    """Преобразует ожидаемые ошибки проверки документа в ответы API."""
    try:
        return await operation
    except ReviewError as error:
        return problem(error)
    except InvalidSelection as error:
        raise HTTPException(422, str(error)) from None


@router.get("/{job_id}/review")
async def review(request: Request, job_id: UUID, who: Owner):
    """Текущее состояние и не более трёх проверенных вариантов на строку."""
    return await handle(c(request).spec_review.review(job_id, who))


@router.post("/{job_id}/internet")
async def internet(request: Request, job_id: UUID, who: Owner, payload: Internet):
    """Только серверный поиск для строк загруженной спецификации."""
    return await handle(c(request).spec_review.internet(job_id, who, payload.model_dump()))


@router.patch("/{job_id}/selection")
async def selection(request: Request, job_id: UUID, who: Owner, payload: Selection):
    """Изменяет выбор одной позиции с пересчётом связанных скидок."""
    return await handle(c(request).spec_review.change(job_id, who, payload.model_dump(mode="json")))


@router.post("/{job_id}/approve")
async def approve(request: Request, job_id: UUID, who: Owner, payload: FinalApproval):
    """Фиксирует согласованные файлы после проверки тарифов без оформления заказа."""
    return await handle(
        c(request).spec_review.change(job_id, who, dict(payload.model_dump(), action="approve"))
    )


async def result(request, job_id, who, ext, stem="result", *, revision=None, version="current"):
    """Автоматический снимок сохраняется. Изменённый Excel публикуется только после утверждения."""
    container = c(request)
    job = await container.spec_jobs.get(job_id, who)
    docs = container.spec_documents
    try:
        validate_job(job, container.settings.spec_retention_hours)
    except ReviewError as error:
        return problem(error)
    state = await docs.review_state(job)
    folder = docs.auto_folder(job)
    if version == "current":
        if revision is not None and state["revision"] != revision:
            raise HTTPException(409, "Документ изменён. Откройте последнюю версию")
        if state["status"] == "approved":
            folder = docs.folder(job_id) / state["publication"]
        elif (
            state["status"] == "draft" or (state.get("web") and ext == "json")
        ) and stem == "result":
            if ext == "xlsx":
                raise HTTPException(409, "Сначала утвердите текущую версию документа")
            try:
                doc = await docs.snapshot(job, await docs.registry(job), state)
            except FileNotFoundError:
                raise HTTPException(410, "Срок хранения результата истёк") from None
            return JSONResponse(
                doc,
                headers={
                    "Cache-Control": "no-store",
                    "Content-Disposition": 'attachment; filename="draft.json"',
                },
            )
    path = folder / (stem + "." + ext)
    if not path.is_file() and stem == "characteristics" and path.with_name("result.json").is_file():
        raise HTTPException(404, "Для этого задания извлечённые характеристики не сохранялись")
    if not path.is_file():
        raise HTTPException(410, "Срок хранения результата истёк")
    if stem == "characteristics":
        return JSONResponse(await docs.facts_view(path), headers={"Cache-Control": "no-store"})
    return FileResponse(
        path,
        headers={"Cache-Control": "no-store"},
        filename=Path(job["filename"]).stem + "_priced." + ext,
        media_type="application/json"
        if ext == "json"
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@router.get("/{job_id}/characteristics.json", response_class=FileResponse)
async def characteristics(request: Request, job_id: UUID, who: Owner):
    return await result(request, job_id, who, "json", "characteristics")


@router.get("/{job_id}/result.xlsx", response_class=FileResponse)
async def excel(
    request: Request,
    job_id: UUID,
    who: Owner,
    revision: int | None = None,
    version: Literal["current", "automatic"] = "current",
):
    return await result(request, job_id, who, "xlsx", revision=revision, version=version)


@router.get("/{job_id}/result.json", response_class=FileResponse)
async def json_result(
    request: Request,
    job_id: UUID,
    who: Owner,
    revision: int | None = None,
    version: Literal["current", "automatic"] = "current",
):
    return await result(request, job_id, who, "json", revision=revision, version=version)
