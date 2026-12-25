# app/presentation/onec_contract.py
"""Документированный профиль общего API спецификаций для обмена с 1С."""

import json
from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.specification_online import WEB_OFFERS_LIMIT

TAG = "1С · Заполнение цен"
GUIDE = """Передайте байты утверждённого документа Mapper с X-API-Key сервиса цен. Для новой операции используйте новый UUID Idempotency-Key. При обрыве повторите те же байты и параметры с прежним ключом. Сохраните job_id. Опрос каждые 3 секунды с конечным сроком ожидания.

| Состояние | Дальше |
|---|---|
| queued | running или cancelled |
| running | succeeded, failed, cancelled или повтор после восстановления аренды |
| failed, cancelled | остановите опрос. При отмене только поиска доступен частичный обзор |
| succeeded | доступны снимки из available_versions до expires_at |
| automatic | selection → draft, approve → approved |
| draft | selection → draft, approve → approved |
| approved | неизменяемый снимок владельца |

При stale заново запросите review. При terms проверьте changes и только после согласования повторите запрос с confirmation. Версия current может быть черновиком. Для записи после согласования дождитесь approval_status=approved в состоянии задания цен и получите version=approved&view=onec. Не используйте status или job_id исходника Mapper для подтверждения расчёта. Номера row_id — строки с нуля, независимо от index Mapper. Получите все choices одним GET review. При выборе передайте только revision, row_id, action и offer_id. После clear список сохраняется. PATCH возвращает все затронутые строки и общие итоги. raw_price без пересчёта не является стоимостью партии. Стоимость партии берите из total. Цену за исходную единицу берите из source_unit_price. Поиск по артикулу и названию включён. При отсутствии обычной цены допустимый ориентир включается в бюджет один раз и требует согласования. Расчёт использует опубликованные цены, сохранённые котировки и соглашения. Единственный переключатель web=true у 1С разрешает платный поиск Kimi только по строкам без видимого местного предложения. Карточка без цены или ориентир уже считаются предложением. По умолчанию поиск выключен. Для новых заданий ждите первого ready=true после обоих этапов. Пока идёт обработка, review, выбор, утверждение и скачивание вернут 409 pending. При web.status=paused остановите опрос, покажите web.paused и web.retry_at. Продолжение и отдельная отмена доступны через /internet с текущей revision. Отдельная отмена открывает только частичный обзор и current, утверждение требует явного finish_web=true. Проверяйте web.errors и причины строк. В первом automatic массивам choices и web_choices соответствуют pricing.offers и pricing.web_offers. При последующем поиске и ручном выборе automatic не меняется. Обновление поставщиков выполняется отдельно."""
EXAMPLES = Path(__file__).parent / "static" / "onec"


class Extensible(BaseModel):
    model_config = ConfigDict(extra="allow")


class Source(Extensible):
    Caption: str
    Units: str | None = None
    Quantity: str | int | float | None = None
    Brand: str | None = None
    Article: str | None = None
    Note: str | None = None
    UserComment1: str | None = None
    Pages: str | None = None


class Binding(Extensible):
    guid: str | None = None
    onec_guid: str | None = None


class MapperRow(Extensible):
    source: Source | None = None
    index: int | None = None
    onec: Binding | None = None
    matching: dict | None = None


class MapperDocument(Extensible):
    items: list[MapperRow | Source]


class Accepted(BaseModel):
    job_id: UUID
    total: int
    links: dict[str, str]


class Job(Extensible):
    job_id: UUID
    status: Literal["queued", "running", "succeeded", "failed", "cancelled"]
    progress: dict
    ready: bool
    web_complete: bool = True
    web: dict | None = None
    approval_status: str | None
    revision: int | None
    available_versions: list[str]
    expires_at: datetime | None
    error: str | None
    error_code: str | None
    links: dict[str, str]


class Tariff(Extensible):
    product_id: str | None
    offer_id: str | None
    supplier_id: str | None
    offer_version_id: str | None
    product_card_url: str | None
    offer_url: str | None
    source_url: str | None
    web_offer_url: str | None
    purchase_price: str | None
    source_unit_price: str | None
    effective_unit_price: str | None
    source_unit: str | None
    supplier_unit: str | None
    supplier_quantity: str | None
    actual_quantity: str | None
    pack_size: str | None
    excess_quantity: str | None
    total: str | None
    currency: str | None
    price_date: str | None
    vat_basis: str | None
    vat_rate: str | None
    match_status: str
    status: str
    reason: str | None


class Offer(Tariff):
    """Тариф одного поставщика. Выбор возможен только по offer_id в этой строке."""

    product_name: str | None
    product_article: str | None
    product_mpn: str | None
    supplier_name: str | None
    supplier_sku: str | None
    price_type: str | None
    source_type: str | None
    raw_price: str | None
    raw_unit: str | None
    quantity_note: str | None
    pricing_eligibility: str
    verified: bool | None = None
    checked_at: str | None = None
    evidence: str | None = None
    manual_only: bool
    selectable: bool
    requires_confirmation: bool
    is_estimated: bool
    order_allowed: bool
    warnings: list[str]
    differences: list[str]
    calculation_error: str | None


class Nearest(Extensible):
    """Только просмотр, без идентификатора для выбора."""

    product_id: str | None
    product_name: str | None
    product_card_url: str | None
    reason: str
    selectable: Literal[False]


class Pricing(Tariff):
    row_id: str
    revision: int
    approval_status: Literal["automatic", "draft", "approved"]
    product_name: str | None
    product_article: str | None
    product_mpn: str | None
    supplier_name: str | None
    supplier_sku: str | None = None
    price_type: str | None
    source_type: str | None
    raw_price: str | None = None
    raw_unit: str | None = None
    calculation_error: str | None = None
    quantity_note: str | None
    pricing_eligibility: str
    nearest: Nearest | None = None
    contract_price: str | None
    retail_price: str | None
    discount_percent: str | None
    last_checked_at: str | None
    stale_warning: str | None
    reason_code: str
    is_estimated: bool
    requires_confirmation: bool
    order_allowed: bool
    selection_source: str
    warnings: list[str]
    offers: list[Offer] = Field(max_length=3)
    web_offers: list[Offer] = Field(default_factory=list, max_length=WEB_OFFERS_LIMIT)


class ResultItem(MapperRow):
    pricing: Pricing


class Summary(Extensible):
    total: int
    priced: int
    unpriced: int
    exact_priced: int
    preliminary_priced: int
    reference_count: int
    included_reference_count: int
    main_total: str
    included_reference_total: str
    budget_total: str
    currency: str
    warnings: list[str]


class PricedDocument(Extensible):
    items: list[ResultItem]
    pricing_summary: Summary


class ReviewRow(Extensible):
    row_id: str
    name: str
    unit: str
    quantity: str
    selected_offer_id: str | None
    selected_product_id: str | None
    selected_offer_version_id: str | None
    selection_source: str
    reason: str | None
    warnings: list[str]
    nearest: Nearest | None
    choices: list[Offer] = Field(max_length=3)
    web_choices: list[Offer] = Field(default_factory=list, max_length=WEB_OFFERS_LIMIT)


class Review(Extensible):
    job_id: UUID
    revision: int
    status: Literal["automatic", "draft", "approved"]
    web: dict | None = None
    rows: list[ReviewRow]
    summary: dict


class Problem(Extensible):
    code: str
    detail: str | list
    changes: list[dict] | None = None
    confirmation: str | None = None
    summary: dict | None = None
    review: Review | None = None


ERRORS = {
    code: dict(model=Problem, description=msg)
    for code, msg in {
        401: "Проверьте ключ сервиса цен",
        403: "Действие запрещено",
        404: "Задание недоступно",
        409: "Проверьте ключ повтора, ревизию, состояние и изменения условий",
        410: "Срок хранения истёк",
        413: "Превышен размер тела",
        422: "Исправьте поля или опции",
        429: "Ограничение частоты на прокси",
        503: "Временно недоступно",
    }.items()
}


def example(name: str, origin: str = "") -> dict:
    """Ссылки на карточки в примерах используют тот же адрес, что рабочие результаты."""
    doc = json.loads((EXAMPLES / (name + ".json")).read_text("utf8"))
    if origin:
        for item in doc["items"]:
            price = item.get("pricing", {})
            for obj in [price, *price.get("offers", [])]:
                for field in ("product_card_url", "offer_url"):
                    if obj.get(field):
                        obj[field] = origin + "/?" + obj[field].split("?", 1)[1]
    return doc


def install_schema(app):
    """Расширяет описание потокового приёма JSON, не загружая вторую копию тела в API."""
    original = app.openapi

    def schema():
        if app.openapi_schema:
            return app.openapi_schema
        data = original()
        components = data["components"]
        request = MapperDocument.model_json_schema(ref_template="#/components/schemas/{model}")
        components["schemas"].update(request.pop("$defs", {}))
        components["schemas"]["MapperDocument"] = request
        settings = app.state.container.settings
        origin = settings.catalog_origin
        root = "/api/v1/specification-pricing"
        post = data["paths"][root + "/import-json"]["post"]
        post["description"] += (
            f"\n\nСервис цен — `{origin}{root}`. "
            f"Spec Mapper — `{settings.onec_mapper_origin}/api/v1/specifications`. "
            "Используйте разные ключи X-API-Key. Если утверждённые байты уже в 1С, "
            "запрос к Mapper не нужен."
            "\n\nКоммерческие реквизиты задаются сервером 1С через query без изменения байтов Mapper. "
            "Допустимы organization_guid, contract_guid (UUID), project_code (до 120 символов), "
            "comparison_currency (по умолчанию RUB) и tax_comparison_mode (estimate, with_vat или without_vat). "
            "Для повтора используйте неизменные реквизиты, тело и Idempotency-Key."
        )
        post["requestBody"] = {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/MapperDocument"},
                    "example": example("request"),
                }
            },
        }
        # Те же примеры используются при проверке модулей в учебной базе и в ZIP.
        from app.presentation.onec_examples import demonstration

        demo = demonstration(origin)
        endpoints = data["paths"]
        for suffix, method, result, requests in (
            ("review", "get", "04-review", ()),
            (
                "selection",
                "patch",
                "06-switch-response",
                ("06-switch-request", "07-clear-request", "08-reset-request", "09-raw-request"),
            ),
            ("approve", "post", "13-approved-review", ("12-approve", "terms-confirm")),
        ):
            op = endpoints[root + "/{job_id}/" + suffix][method]
            op["responses"]["200"]["content"]["application/json"]["example"] = demo[result]
            if requests:
                op["requestBody"]["content"]["application/json"]["examples"] = {
                    name: dict(value=demo[name]) for name in requests
                }
                op["responses"]["409"]["content"]["application/json"]["examples"] = {
                    name: dict(value=demo[name]) for name in ("terms-409", "stale-409")
                }
        get = endpoints[root + "/{job_id}/result.json"]["get"]
        body = get["responses"]["200"].setdefault("content", {}).setdefault("application/json", {})
        body.update(
            schema={"$ref": "#/components/schemas/PricedDocument"},
            examples={key: {"value": example(key, origin)} for key in ("automatic", "unpriced")}
            | {"approved": {"value": demo["14-approved"]}},
        )
        return data

    app.openapi = schema
