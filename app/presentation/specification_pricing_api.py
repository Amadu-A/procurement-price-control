# app/presentation/specification_pricing_api.py
"""Асинхронный API спецификаций и операторское управление товарным индексом."""

from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import (
    APIRouter,
    Depends,
    File,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.application.specification_review import ReviewError, require_publication, validate_job
from app.domain.catalog import fingerprint
from app.domain.specification_online import ONEC_WEB_MODE, display_job, first_web_run, web_completed
from app.domain.specification_review import InvalidSelection, initial
from app.infrastructure.storage import safe_name
from app.presentation.catalog_api import c
from app.presentation.onec_contract import ERRORS, TAG, Accepted, Job, PricedDocument, Review
from app.presentation.security import actor, check

router = APIRouter(
    prefix="/api/v1/specification-pricing", tags=["Заполнение цен"], responses=ERRORS
)


class Commercial(BaseModel):
    """Реквизиты совместимости, не опции запуска поиска."""

    organization_guid: UUID | None = None
    # Пустое новое поле сохраняет отпечаток запросов прежних клиентов.
    contract_guid: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    project_code: str | None = Field(default=None, max_length=120)
    comparison_currency: str = Field(default="RUB", pattern="^[A-Z]{3}$")
    tax_comparison_mode: Literal["estimate", "with_vat", "without_vat"] = "estimate"


class Options(Commercial):
    web: bool = False
    web_mode: Literal["missing", "unconfirmed", "all", "no_local_offers"] = "all"
    web_region: str | None = Field(default=None, max_length=100, pattern=r"^[\w .,-]+$")

    def effective(self, settings, *, machine: bool) -> dict:
        data = self.model_dump(mode="json", exclude={"web_mode", "web_region"})
        data.update(articles=True, names=True, budget=True, refresh=False)
        if self.web:
            if machine:
                data["web_snapshot"] = True
            data.update(
                web_mode=ONEC_WEB_MODE if machine else self.web_mode,
                web_provider="kimi",
                web_region=settings.spec_web_region
                if machine
                else self.web_region or settings.spec_web_region,
            )
        return data


def mapper_options(request: Request, web: bool = False) -> Options:
    """Старые коммерческие query-поля читаются вне публичных настроек запуска."""
    try:
        return Options(
            web=web,
            **{
                k: request.query_params[k]
                for k in Commercial.model_fields
                if k in request.query_params
            },
        )
    except ValidationError as error:
        raise HTTPException(
            422,
            "Некорректные коммерческие реквизиты: "
            + ", ".join(str(entry["loc"][0]) for entry in error.errors()),
        ) from None


API_KEY = APIKeyHeader(name="X-API-Key", scheme_name="OneCKey", auto_error=False)


def owner(request: Request, supplied: Annotated[str | None, Depends(API_KEY)] = None):
    settings = c(request).settings
    key = request.headers.get("X-API-Key", "")
    for name, value in (
        ("extracting", settings.spec_extracting_key),
        ("mapper", settings.spec_mapper_key),
    ):
        if check(key, value.get_secret_value()):
            return name
    if supplied is not None and not check(key, settings.onec_api_key.get_secret_value()):
        raise HTTPException(401, "Недействительный ключ API")
    return actor(request, onec=True)


Params = Annotated[Options, Query()]
Owner = Annotated[str, Depends(owner)]
Key = Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=160)]
Upload = Annotated[UploadFile, File()]


@router.get("/kimi/balance", summary="Проверить баланс Kimi в сеансе оператора")
async def kimi_balance(request: Request):
    actor(request)
    return JSONResponse(
        await c(request).kimi.balance(), headers={"Cache-Control": "private, no-store"}
    )


def links(ident):
    path = f"/api/v1/specification-pricing/{ident}"
    return dict(
        status=path,
        review=path + "/review",
        automatic=path + "/result.json?version=automatic&view=onec",
        approved=path + "/result.json?version=approved&view=onec",
    )


async def job_view(container, job):
    done = job.get("finished_at")
    hours = container.settings.spec_retention_hours
    versions = []
    state = {}
    status = job["status"]
    error = job.get("error")
    if error and job.get("actor") == "1c":
        error = "Не удалось выполнить расчёт"
    progress = {k: v for k, v in job["progress"].items() if k not in {"result_path", "caption_key"}}
    if job["status"] == "succeeded":
        try:
            validate_job(job, hours)
        except ReviewError as error:
            return problem(error)
        state = await container.spec_documents.review_state(job)
        web = state.get("web", {})
        if first_web_run(job, state):
            failed = web.get("status") == "failed"
            status = "failed" if failed else "running"
            error = state.get("publication_error") if failed else None
            progress = {
                **{k: progress[k] for k in ("warning", "search_mode") if k in progress},
                "stage": error
                or web.get("paused")
                or ("Формирование результата" if web_completed(state) else "Поиск в интернете"),
                "total": progress.get("total", 0),
                "processed": progress.get("processed", 0),
            }
        elif state.get("partial_web"):
            if state["status"] != "approved":
                status = "cancelled"
        else:
            versions.append("automatic")
            summary = state.get("automatic_summary", {})
            progress.update({k: summary[k] for k in progress.keys() & summary.keys()})
            if summary:
                progress["web_pending"] = bool(web.get("todo"))
        if state["status"] == "approved":
            versions.append("approved")
    return {
        "job_id": job["id"],
        "status": status,
        "filename": job["filename"],
        "error": error,
        "error_code": status if status in ("failed", "cancelled") else None,
        "ready": bool(versions),
        "web": display_job(state),
        "web_complete": (
            bool(versions) and web_completed(state) and not state.get("partial_web")
            if job["parameters"].get("web_snapshot")
            or (job.get("actor") == "1c" and state.get("web"))
            else not bool(state.get("web", {}).get("todo"))
            and (bool(versions) or not job["parameters"].get("web"))
        ),
        "approval_status": state.get("status") if versions else None,
        "revision": state.get("revision"),
        "available_versions": versions,
        "retention_hours": hours,
        "expires_at": done + timedelta(hours=hours) if done else None,
        "links": links(job["id"]),
        "progress": progress,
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
        options = params.effective(container.settings, machine=who == "1c")
        digest = sha256(body).hexdigest()
        signature = fingerprint([name, digest, options])
        actual = await container.spec_jobs.create(
            who,
            "spec_pricing",
            options,
            key,
            signature,
            document_digest=digest,
            ident=ident,
            filename=name,
            total=total,
        )
        keep = actual == ident
        return {"job_id": actual, "total": total, "links": links(actual)}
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
    tags=[TAG],
    responses={202: {"model": Accepted}},
    summary="Передать исходный JSON Mapper",
)
async def import_json(
    request: Request,
    who: Owner,
    params: Annotated[Options, Depends(mapper_options)],
    key: Key = None,
):
    """Принимает JSON Mapper. У 1С web=true ищет только строки без местных предложений. Первый ready=true открывает общий automatic."""
    limit = c(request).settings.spec_max_bytes
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise HTTPException(413, f"Тело запроса — не более {limit} байт")
        data.extend(chunk)
    return await submit(request, who, "specification.json", bytes(data), params, key)


@router.get("/index", summary="Состояние поиска, совместимость и доставка изменений каталога")
async def index_status(request: Request, response: Response, who: Owner):
    response.headers["Cache-Control"] = "private, no-store"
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


@router.get(
    "/{job_id}", tags=[TAG], responses={200: {"model": Job}}, summary="Проверить состояние расчёта"
)
async def status(request: Request, job_id: UUID, who: Owner):
    """У 1С проверяйте web.status до ready. При paused остановите опрос до решения оператора."""
    return await job_view(c(request), await c(request).spec_jobs.get(job_id, who))


@router.post(
    "/{job_id}/cancel", tags=[TAG], responses={200: {"model": Job}}, summary="Отменить расчёт"
)
async def cancel(request: Request, job_id: UUID, who: Owner):
    try:
        job = await c(request).spec_review.cancel_job(job_id, who)
    except ReviewError as error:
        return problem(error)
    return await job_view(c(request), job)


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
    action: Literal["start", "cancel", "resume"]
    web: bool = False
    row_id: str | None = Field(None, pattern="^(0|[1-9][0-9]{0,5})$")
    mode: Literal["missing", "unconfirmed", "all", "no_local_offers"] = "all"
    region: str | None = Field(default=None, max_length=100, pattern=r"^[\w .,-]+$")


class Selection(Approval):
    """Запрос не принимает коммерческие значения или признаки допуска к заказу."""

    row_id: str = Field(pattern="^(0|[1-9][0-9]{0,5})$")
    action: Literal["select", "clear", "reset"]
    offer_id: UUID | None = None
    tariff_id: str | None = Field(None, pattern="^[0-9a-f]{64}$", exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def consistent(self):
        """Запрещает неоднозначные сочетания действия и предложения."""
        if (self.action == "select") != (self.offer_id is not None):
            raise ValueError("Укажите предложение только для действия select")
        if self.tariff_id and self.action != "select":
            raise ValueError("Идентификатор тарифа доступен только при выборе предложения")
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


@router.get(
    "/{job_id}/review",
    tags=[TAG],
    responses={200: {"model": Review}},
    summary="Получить ревизию и варианты",
)
async def review(request: Request, job_id: UUID, who: Owner):
    """Текущее состояние, до трёх предложений из базы и до пяти из интернета на строку."""
    return await handle(c(request).spec_review.review(job_id, who))


@router.post("/{job_id}/internet")
async def internet(request: Request, job_id: UUID, who: Owner, payload: Internet):
    """Только серверный поиск для строк загруженной спецификации."""
    return await handle(
        c(request).spec_review.internet(job_id, who, payload.model_dump(exclude_unset=True))
    )


@router.patch(
    "/{job_id}/selection",
    tags=[TAG],
    responses={200: {"model": Review}},
    summary="Изменить выбор строки",
)
async def selection(request: Request, job_id: UUID, who: Owner, payload: Selection):
    """Изменяет выбор одной позиции с пересчётом связанных скидок."""
    return await handle(c(request).spec_review.change(job_id, who, payload.model_dump(mode="json")))


@router.post(
    "/{job_id}/approve",
    tags=[TAG],
    responses={200: {"model": Review}},
    summary="Зафиксировать текущую версию",
)
async def approve(request: Request, job_id: UUID, who: Owner, payload: FinalApproval):
    """Фиксирует согласованные файлы после проверки тарифов без оформления заказа."""
    return await handle(
        c(request).spec_review.change(job_id, who, dict(payload.model_dump(), action="approve"))
    )


async def result(
    request, job_id, who, ext, stem="result", *, revision=None, version="current", view="full"
):
    """Утверждённый архив неизменен. Черновики собираются из зафиксированной ревизии."""
    container = c(request)
    job = await container.spec_jobs.get(job_id, who)
    docs = container.spec_documents
    try:
        validate_job(job, container.settings.spec_retention_hours)
        state = await docs.review_state(job)
        require_publication(job, state, automatic=version == "automatic")
    except ReviewError as error:
        return problem(error)
    folder = docs.auto_folder(job)
    preview = None
    automatic = docs.original_export(state)
    frozen = state.get("automatic_publication") and (
        version == "automatic"
        or version == "current"
        and state["revision"] == state["automatic_revision"]
    )
    if frozen:
        folder = docs.folder(job_id) / state["automatic_publication"]
    if version == "approved":
        if state["status"] != "approved":
            return problem(ReviewError("Документ ещё не утверждён", "not_approved"))
        folder = docs.folder(job_id) / state["publication"]
    if version == "current":
        if revision is not None and state["revision"] != revision:
            raise HTTPException(409, "Документ изменён. Откройте последнюю версию")
        if state["status"] == "approved":
            folder = docs.folder(job_id) / state["publication"]
        elif (
            not frozen
            and ext == "json"
            and stem == "result"
            and (not automatic or state["status"] == "draft" or state.get("web"))
        ):
            try:
                doc = await docs.snapshot(
                    job, await docs.registry(job), state, public=view == "full"
                )
                if view == "onec":
                    doc = await docs.onec_view(draft=doc)
            except FileNotFoundError:
                raise HTTPException(410, "Срок хранения результата истёк") from None
            return JSONResponse(
                doc,
                headers={
                    "Cache-Control": "no-store",
                    "Content-Disposition": 'attachment; filename="draft.json"',
                },
            )
    if (
        ext == "xlsx"
        and not frozen
        and state["status"] != "approved"
        and not (
            automatic
            and (version == "automatic" or state["revision"] == 0 and not state.get("web"))
        )
    ):
        try:
            preview = await docs.preview(
                job, initial() if version == "automatic" else state, version
            )
        except FileNotFoundError:
            raise HTTPException(410, "Срок хранения результата истёк") from None
    path = preview or folder / (stem + "." + ext)
    if not path.is_file() and stem == "characteristics" and path.with_name("result.json").is_file():
        raise HTTPException(404, "Для этого задания извлечённые характеристики не сохранялись")
    if not path.is_file():
        raise HTTPException(410, "Срок хранения результата истёк")
    if view == "onec":
        try:
            document = await docs.onec_view(path)
        except FileNotFoundError:
            raise HTTPException(410, "Срок хранения результата истёк") from None
        return JSONResponse(
            document,
            headers={
                "Cache-Control": "no-store",
                "Content-Disposition": 'attachment; filename="priced.json"',
            },
        )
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


@router.get(
    "/{job_id}/result.json",
    response_class=FileResponse,
    tags=[TAG],
    responses={200: {"model": PricedDocument}},
    summary="Скачать JSON с ценами",
)
async def json_result(
    request: Request,
    job_id: UUID,
    who: Owner,
    revision: int | None = None,
    version: Literal["current", "automatic", "approved"] = "current",
    view: Literal["full", "onec"] = "full",
):
    """Для записи из 1С укажите view=onec и version=approved. automatic служит для сверки, current включает черновики."""
    return await result(request, job_id, who, "json", revision=revision, version=version, view=view)
