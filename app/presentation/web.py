# app/presentation/web.py
"""Серверные страницы для каталога и рабочих операций."""

from base64 import b64encode
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BeforeValidator

from app.application.supplier_enrichment import supplier_url
from app.domain import kipa
from app.domain.catalog import normalized
from app.domain.characteristics import NUM, RANGE
from app.domain.source_schedule import PETROVICH, schedule_timezone
from app.domain.specification_prices import money as rounded_money
from app.presentation.catalog_api import c
from app.presentation.onec_kit import build_sha, package
from app.presentation.security import login

WEB = Path(__file__).parent
templates = Jinja2Templates(directory=WEB / "templates")
# Chromium обновляет значок вкладки при каждой записи History API.
CATALOG_ICON = "data:image/svg+xml;base64," + b64encode(
    (WEB / "static/favicon.svg").read_bytes()
).decode("ascii")
FilterId = Annotated[UUID | None, BeforeValidator(lambda value: value or None)]
router = APIRouter(include_in_schema=False)

NAV = (
    ("/", "База цен", "▤"),
    ("/suppliers", "Поставщики", "▥"),
    ("/prices", "Прайсы", "▧"),
    ("/agreements", "Соглашения", "▣"),
    ("/matching", "Сопоставление", "⌘"),
    ("/specification-pricing", "Заполнение цен", "▧"),
    ("/procurement", "Расчёт закупки", "▦"),
    ("/settings", "Настройки", "⚙"),
    ("/journal", "Журнал", "◷"),
)


def money(value) -> str:
    return (
        f"{rounded_money(Decimal(value)):,.2f}".replace(",", " ").replace(".", ",")
        if value is not None
        else "—"
    )


def days(value: int) -> str:
    """Форматирует подтверждённый срок поставки в календарных днях."""
    n = int(value)
    word = (
        "дней"
        if 11 <= n % 100 <= 14
        else {1: "день", 2: "дня", 3: "дня", 4: "дня"}.get(n % 10, "дней")
    )
    return f"{n} {word}"


def identifiers(mpn: str | None, articles: list) -> list[tuple[str, str]]:
    """Объединяет подписи лишь для буквально совпадающих MPN и артикула."""
    available = {normalized(value): value for value in articles if value}
    pairs = []
    if mpn:
        same = available.pop(normalized(mpn), None)
        pairs.append(("MPN / Артикул" if same else "MPN", mpn))
    if available:
        pairs.append(("Артикул", ", ".join(available.values())))
    return pairs


def number(value) -> str:
    return f"{value:,}".replace(",", " ")


def characteristic_value(fact: dict) -> str:
    value = fact["value"]
    return (
        value.replace(".", ",")
        if fact.get("unit") and (NUM.fullmatch(value) or RANGE.fullmatch(value))
        else value
    )


def local_moment(value, timezone: str, *, seconds: bool = False) -> str:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return "—"
    if not value:
        return "—"
    if seconds and value.microsecond:
        # Нижняя граница ожидания не должна оказаться раньше срока из-за усечения.
        value += timedelta(seconds=1)
    pattern = "%d.%m.%Y %H:%M:%S" if seconds else "%d.%m.%Y %H:%M"
    return value.astimezone(ZoneInfo(timezone)).strftime(pattern)


def publication_stamp(value: str | None) -> str:
    """Сохраняет точность даты из прайса без пересчёта часового пояса."""
    if not value:
        return "—"
    value = str(value)
    try:
        return datetime.fromisoformat(value).strftime(
            "%d.%m.%Y %H:%M:%S" if len(value) > 10 else "%d.%m.%Y"
        )
    except ValueError:
        return value


def adl_evidence(value: str | None, *, rate: bool = False) -> str | None:
    """В сохранённых основаниях допускаются только ссылки на поставщика и ЦБ РФ."""
    if not value or not supplier_url(value):
        return None
    address = urlsplit(value)
    allowed = {"www.cbr.ru", "cbr.ru"} if rate else {"adl.ru", "www.adl.ru"}
    return value if address.scheme == "https" and address.hostname in allowed else None


def cnp_evidence(value: str | None) -> str | None:
    """В карточке CNP открываем только публичный оригинал поставщика."""
    if not value or not supplier_url(value):
        return None
    address = urlsplit(value)
    if address.scheme == "https" and address.hostname in {"www.cnprussia.ru", "cnprussia.ru"}:
        return value
    return None


def kipa_evidence(value: str | None) -> str | None:
    """В журнале и карточке разрешены только ссылки на документы самой КИПА."""
    if value and supplier_url(value):
        address = urlsplit(value)
        if (
            address.scheme == "https"
            and address.hostname in kipa.HOSTS
            and (address.path == "/docs/" or address.path.lower().startswith("/assets/docs/"))
        ):
            return value
    return None


def metallservis_evidence(value: str | None) -> str | None:
    """В журнале разрешена только ссылка на общий архив московского прайса."""
    if value and supplier_url(value):
        address = urlsplit(value)
        if (
            address.scheme == "https"
            and address.hostname in {"mc.ru", "www.mc.ru"}
            and address.path == "/prices/metserv.zip"
        ):
            return value
    return None


def ridan_evidence(value: str | None) -> str | None:
    """Ссылка на публикацию в карточке и истории доступна только на сайте Ридан."""
    if not value or not supplier_url(value):
        return None
    address = urlsplit(value)
    if address.scheme == "https" and address.hostname in {"ridan.ru", "www.ridan.ru"}:
        return value
    return None


def cnp_limits(groups: list[dict]) -> list[tuple[str, str]]:
    """Общие пределы серии видны рядом с параметрами модели только в представлении."""
    limits: list[tuple[str, str]] = []
    for group in groups:
        for offer in group["offers"]:
            terms = offer.get("terms_source_terms") or {}
            if terms.get("cnp"):
                for name, value in (terms.get("limits") or {}).items():
                    limits.append((name, f"{value} · по серии CNP"))
    return list(dict.fromkeys(limits))


templates.env.filters.update(
    adl_evidence=adl_evidence,
    cnp_evidence=cnp_evidence,
    kipa_evidence=kipa_evidence,
    ridan_evidence=ridan_evidence,
    metallservis_evidence=metallservis_evidence,
    cnp_limits=cnp_limits,
    publication_stamp=publication_stamp,
    local_moment=local_moment,
    money=money,
    number=number,
    days=days,
    identifiers=identifiers,
    characteristic_value=characteristic_value,
)


def page(request: Request, template: str, title: str, **context):
    return templates.TemplateResponse(
        request=request,
        name=template + ".html",
        context={
            "nav": NAV,
            "supplier_timezone": c(request).settings.supplier_timezone,
            "title": title,
            "operator": request.session.get("operator"),
            "csrf": request.session.get("csrf", ""),
            **context,
        },
    )


@router.get("/onec/pricing.zip")
def onec_download(request: Request):
    """Скачать модули 1С, документацию и контракт этого экземпляра сервиса."""
    settings = c(request).settings
    data = package(request.app.openapi(), settings.catalog_origin, settings.onec_mapper_origin)
    return Response(
        data,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="procurement-1c-{build_sha()[:12]}.zip"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/specification-pricing")
async def pricing_specification(request: Request):
    return page(
        request,
        "specification_pricing",
        "Заполнение цен",
        public_origin=c(request).settings.catalog_origin,
        mapper_origin=c(request).settings.onec_mapper_origin,
        kit_sha=build_sha(),
        buyers=await c(request).catalog.personal_buyers()
        if request.session.get("operator")
        else [],
    )


@router.get("/")
async def home(
    request: Request,
    q: str = Query("", max_length=240),
    supplier: FilterId = None,
    maker: FilterId = None,
    source: FilterId = None,
    multi_supplier: bool = False,
    p: int = Query(1, ge=1, le=100000),
    product: UUID | None = None,
):
    catalog = c(request).catalog
    filters = {
        k: v
        for k, v in {
            "q": q,
            "supplier": supplier,
            "maker": maker,
            "source": source,
            "multi_supplier": int(multi_supplier),
        }.items()
        if v
    }
    if product:
        return page(
            request,
            "catalog",
            "База цен",
            standalone=True,
            favicon=CATALOG_ICON,
            detail_filters=urlencode({**filters, "p": p} if p != 1 else filters),
            **drawer_context(await catalog.product_detail(product, multi_supplier=multi_supplier)),
        )
    totals = await catalog.header()
    result = await catalog.search(
        q.strip(),
        supplier,
        maker,
        source,
        p,
        50,
        multi_supplier=multi_supplier,
        clamp=True,
    )
    p = result["page"]
    suppliers, sources, makers = await catalog.directory()
    return page(
        request,
        "catalog",
        "База цен",
        data=result,
        favicon=CATALOG_ICON,
        totals=totals,
        suppliers=suppliers,
        sources=sources,
        makers=makers,
        stats_interval=catalog.stats_interval,
        query=q,
        supplier=supplier,
        maker=maker,
        source=source,
        multi_supplier=multi_supplier,
        pages=max(1, (result["total"] + 49) // 50),
        filters=urlencode(filters),
        detail_filters=urlencode({**filters, "p": p}),
    )


@router.get("/catalog/stats")
async def catalog_header(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await c(request).catalog.header()


def drawer_context(selection: dict) -> dict:
    """Показывает в заголовке артикулы действующих предложений общей карточки."""
    grouped = {}
    for offer in selection["selected"]:
        group = grouped.setdefault(
            offer["supplier_id"], {"name": offer["supplier_name"], "offers": [], "history": []}
        )
        group["history"].append(offer)
        if offer["is_available_in_source"]:
            group["offers"].append(offer)
    return {
        **selection,
        "supplier_groups": list(grouped.values()),
        "articles": [
            o["supplier_article"]
            for o in selection["selected"]
            if o["is_available_in_source"] and o["supplier_article"]
        ],
    }


@router.get("/catalog/products/{product_id}/drawer", response_class=HTMLResponse)
async def product_drawer(
    request: Request,
    product_id: UUID,
    supplier: FilterId = None,
    source: FilterId = None,
    maker: FilterId = None,
    multi_supplier: bool = False,
):
    """Возвращает только боковую карточку, без повторного поиска товаров."""
    selection = await c(request).catalog.product_detail(product_id, multi_supplier=multi_supplier)
    visible = (
        (not multi_supplier or selection["summary"]["supplier_count"] >= 2)
        and (not maker or selection["detail"]["manufacturer_id"] == maker)
        and (
            not (supplier or source)
            or any(
                o["is_available_in_source"]
                and (not supplier or o["supplier_id"] == supplier)
                and (not source or o["source_id"] == source)
                for o in selection["selected"]
            )
        )
    )
    return templates.TemplateResponse(
        request=request,
        name="product_drawer.html",
        context={
            **drawer_context(selection),
            "close_url": "/",
            "visible": visible,
            "operator": request.session.get("operator"),
        },
    )


def _series_result(source: dict, job: dict | None) -> dict:
    """Результат приёмки отделён от проверки ссылки и от сохранённой версии."""
    status = (job or {}).get("status")
    progress = (job or {}).get("progress") or {}
    active = status in ("queued", "running")
    if active:
        message = progress.get("stage") or ("В очереди" if status == "queued" else "Обработка")
    elif status in ("failed", "cancelled") or source.get("last_error"):
        message = "Ошибка обновления" if status != "cancelled" else "Остановлено"
        status = "failed"
    elif (
        source.get("adapter") in {"ldrf", "cnp", "ridan", "metallservis"} or source.get("is_kipa")
    ) and not source.get("accepted_at"):
        message = "Прайс не принят" if source.get("connection_checked_at") else "Не проверено"
        status = None
    elif status == "succeeded" or source.get("accepted_at"):
        status = "succeeded"
        if progress.get("unchanged_file") or progress.get("not_modified"):
            message = "Проверено без изменений"
        else:
            count = progress.get("product_rows")
            message = "Прайс принят" + (f" · строк в прайсе · {number(count)}" if count else "")
    else:
        message = "Ожидает первого запуска"
    if (
        source.get("adapter") in {"adl", "cnp", "ridan", "metallservis"}
        and (job or {}).get("status") == "succeeded"
        and progress.get("message")
    ):
        message = progress["message"]
    error = (job or {}).get("error") or source.get("last_error")
    if source.get("adapter") == "cnp" and not active and status == "succeeded":
        series = source["config"].get("cnp_status") or []
        failures = [item for item in series if item["status"] in {"error", "review", "missing"}]
        if failures:
            status = "failed"
            message = "Проверьте результаты по сериям"
            error = error or failures[0].get("reason")
    if source.get("adapter") in {"ridan", "metallservis"} and not active:
        series = progress.get("series") or source["config"].get(f"{source['adapter']}_status") or []
        failures = [
            item for item in series if item["status"] in {"error", "partial", "missing", "review"}
        ]
        if failures and (job or {}).get("status") not in {"failed", "cancelled"}:
            status = "failed"
            message = (
                "Частично обновлено"
                if source["adapter"] == "ridan" and len(failures) < len(series)
                else "Ошибка обновления"
            )
            error = error or failures[0].get("reason")
        elif status == "succeeded" and not series:
            status = None
            message = "Нет результатов по документам"
    return {
        "message": message,
        "status": status,
        "active_id": job["id"] if active else None,
        "error": error,
    }


@router.get("/suppliers")
async def suppliers(request: Request, q: str = Query("", max_length=240)):
    catalog = c(request).catalog
    rows = await catalog.supplier_list(q)
    connections = {}
    if rows:
        sources = await catalog.source_list(supplier_ids=[row["id"] for row in rows])
        for source in sources:
            source["is_kipa"] = kipa.matches(source)
        managed = [
            s
            for s in sources
            if s.get("adapter") in {"fiztech", "adl", "ldrf", "cnp", "ridan", "metallservis"}
            or s["is_kipa"]
        ]
        if managed:
            latest = await catalog.latest_source_jobs([s["id"] for s in managed])
            jobs = {job["source_id"]: job for job in latest}
            for source in managed:
                source["result"] = _series_result(source, jobs.get(source["id"]))
                if source["is_kipa"] or source["adapter"] in {
                    "ldrf",
                    "cnp",
                    "ridan",
                    "metallservis",
                }:
                    source["clock_zone"] = schedule_timezone(
                        source, c(request).settings.supplier_timezone
                    )
                if source["is_kipa"] and request.session.get("operator"):
                    history = await catalog.job_list(source_id=source["id"])
                    source["kipa_errors"] = [job for job in history if job.get("error")]
                if source["adapter"] == "adl":
                    progress = (jobs.get(source["id"]) or {}).get("progress") or {}
                    source["result"]["series"] = progress.get("series") or []
                if source["adapter"] in {"ridan", "metallservis"}:
                    progress = (jobs.get(source["id"]) or {}).get("progress") or {}
                    source["result"]["series"] = (
                        progress.get("series")
                        or source["config"].get(f"{source['adapter']}_status")
                        or []
                    )
            for row in rows:
                owned = [s for s in managed if s["supplier_id"] == row["id"]]
                row["adl"] = next((s for s in owned if s["adapter"] == "adl"), None)
                row["ldrf"] = next((s for s in owned if s["adapter"] == "ldrf"), None)
                row["kipa"] = next((s for s in owned if s["is_kipa"]), None)
                row["ridan"] = next((s for s in owned if s["adapter"] == "ridan"), None)
                row["metallservis"] = next(
                    (s for s in owned if s["adapter"] == "metallservis"), None
                )
                row["cnp"] = next(
                    (s for s in owned if s["adapter"] == "cnp" and s["code"] == "cnp_retail_rf_by"),
                    None,
                )
                if row["cnp"]:
                    row["cnp"]["spares"] = next(
                        (s for s in owned if s["adapter"] == "cnp" and s["code"] == "cnp_spares"),
                        None,
                    )
                series = [s for s in owned if s["adapter"] == "fiztech"]
                if series:
                    row["fiztech"] = {
                        "series": series,
                        "accepted": sum(s["result"]["status"] == "succeeded" for s in series),
                        "pending": sum(bool(s["result"]["active_id"]) for s in series),
                        "online": sum(
                            bool(s["enabled"] and s.get("connection_ok")) for s in series
                        ),
                        "failed": sum(s["result"]["status"] == "failed" for s in series),
                    }
        for source in sources:
            if source["config"].get("listing"):
                source["latest_job"] = await c(request).listings.latest(source["id"])
                source["listing_restriction"] = c(request).jobs.registry_restriction(source)
            elif not request.session.get("operator"):
                continue
            if source["kind"] == "openapi":
                source["token_configured"] = bool(
                    c(request).settings.vi_openapi_token.get_secret_value()
                )
            connections.setdefault(source["supplier_id"], []).append(source)
    return page(request, "suppliers", "Поставщики", rows=rows, query=q, connections=connections)


@router.get("/prices")
async def prices(request: Request, source_id: UUID | None = None):
    catalog = c(request).catalog
    operator = request.session.get("operator")
    owners = await catalog.supplier_choices() if operator else []
    sources = await catalog.source_choices() if operator else []
    # Запуск обхода доступен в карточке. Отдельные прайсы того же поставщика остаются здесь.
    managed_parsers = {PETROVICH, "ldrf", "cnp", "ridan", "metallservis"}
    managed = {r["supplier_id"] for r in sources if r.get("parser") in managed_parsers}
    choices = [r for r in sources if r.get("parser") not in managed_parsers]
    managed.difference_update(r["supplier_id"] for r in choices)
    return page(
        request,
        "prices",
        "Прайсы",
        suppliers=[r for r in owners if r["id"] not in managed],
        sources=choices,
        source_id=source_id,
        jobs=await catalog.job_list(source_id=source_id) if source_id else await catalog.job_list(),
    )


@router.get("/agreements")
async def agreements(request: Request, supplier_id: UUID | None = None):
    return page(
        request,
        "agreements",
        "Соглашения",
        rows=await c(request).agreements.list_current(supplier_id),
        suppliers=await c(request).catalog.supplier_choices(),
    )


@router.get("/matching")
async def matching(request: Request):
    return page(request, "matching", "Сопоставление")


@router.get("/procurement")
async def procurement(request: Request):
    return page(
        request, "procurement", "Расчёт закупки", mapper=bool(c(request).settings.mapper_base_url)
    )


@router.get("/settings")
async def settings(request: Request):
    env = c(request).settings
    return page(
        request,
        "settings",
        "Настройки",
        mapper=bool(env.mapper_base_url),
        onec=bool(env.onec_api_key.get_secret_value()),
        max_size=env.upload_max_bytes // 1048576,
    )


@router.get("/journal")
async def journal(request: Request):
    if not request.session.get("operator"):
        return RedirectResponse("/login", status_code=303)
    return page(request, "journal", "Журнал", rows=await c(request).catalog.journal())


@router.get("/login")
async def login_form(request: Request):
    return page(request, "login", "Вход оператора")


@router.post("/login")
async def login_post(request: Request, password: str = Form(max_length=1024)):
    origin = request.headers.get("origin")
    expected = (
        c(request).settings.app_public_origin or f"{request.url.scheme}://{request.url.netloc}"
    )
    if origin and origin != expected:
        raise HTTPException(403, "Адрес отправителя не совпадает")
    if not login(request, password):
        response = page(request, "login", "Вход оператора", error="Пароль не принят")
        response.status_code = 401
        return response
    return RedirectResponse("/", status_code=303)
