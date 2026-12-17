# app/presentation/onec_contract.py
"""Документированный профиль общего API спецификаций для обмена с 1С."""

import json
from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

TAG = "1С · Заполнение цен"
GUIDE = """Передайте байты утверждённого документа Mapper с X-API-Key сервиса цен. Для новой операции используйте новый UUID Idempotency-Key. При обрыве повторите те же байты и параметры с прежним ключом. Сохраните job_id. Опрос каждые 3 секунды с конечным сроком ожидания.

| Состояние | Дальше |
|---|---|
| queued | running или cancelled |
| running | succeeded, failed, cancelled или повтор после восстановления аренды |
| failed, cancelled | завершено без результата |
| succeeded | готов automatic до expires_at |
| automatic | selection → draft, approve → approved |
| draft | selection → draft, approve → approved |
| approved | неизменяемый снимок владельца |

При stale заново запросите review. При terms проверьте changes и только после согласования повторите запрос с confirmation. Версия current может быть черновиком. Для переноса используйте automatic или approved и view=onec. Стоимость партии берите из total. Цену за исходную единицу берите из source_unit_price. Поиск по артикулу и названию включён. При отсутствии обычной цены допустимый ориентир включается в бюджет один раз и требует согласования. Расчёт использует опубликованные цены, сохранённые котировки и соглашения. Единственный переключатель web=true добавляет интернет-поиск. По умолчанию он выключен. Обновление поставщиков выполняется отдельно."""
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
    approval_status: str | None
    available_versions: list[str]
    expires_at: datetime | None
    error: str | None
    error_code: str | None
    links: dict[str, str]


class Offer(Extensible):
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


class Pricing(Offer):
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
    offers: list[Offer]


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


class Review(Extensible):
    revision: int
    status: str
    rows: list[dict]
    summary: dict


class Problem(Extensible):
    code: str
    detail: str | list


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


def example(name):
    return json.loads((EXAMPLES / (name + ".json")).read_text("utf8"))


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
        root = "/api/v1/specification-pricing"
        post = data["paths"][root + "/import-json"]["post"]
        post["requestBody"] = {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/MapperDocument"},
                    "example": example("request"),
                }
            },
        }
        get = data["paths"][root + "/{job_id}/result.json"]["get"]
        body = get["responses"]["200"].setdefault("content", {}).setdefault("application/json", {})
        body.update(
            schema={"$ref": "#/components/schemas/PricedDocument"},
            examples={key: {"value": example(key)} for key in ("automatic", "unpriced")},
        )
        return data

    app.openapi = schema
