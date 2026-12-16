# app/application/specification_review.py
"""Проверка ревизии и коммерческих условий для подтверждения расчёта без оформления заказа."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from app.application.timing import timed
from app.domain.catalog import fingerprint
from app.domain.specification_recalculation import propose, recalculate, targets
from app.domain.specification_review import InvalidSelection, present, totals


class ReviewError(Exception):
    """Ожидаемая ошибка с актуальным снимком или описанием изменения условий."""

    def __init__(self, reason: str, code: str, **data):
        super().__init__(reason)
        self.code = code
        self.data = data


def validate_job(job: dict, hours: int) -> None:
    """Срок доступности отсчитывается от завершения расчёта, независимо от уборки файлов."""
    if job["status"] != "succeeded":
        raise ReviewError("Результат ещё не готов", "pending")
    if job["parameters"].get("expired") or job["finished_at"] + timedelta(
        hours=hours
    ) <= datetime.now(UTC):
        raise ReviewError("Срок хранения результата истёк", "expired")


def response(job: dict, rows: list[dict], state: dict, changed: set | None = None) -> dict:
    """Для изменения передаются только затронутые строки. Сумма всегда относится ко всей книге."""
    return dict(
        job_id=str(job["id"]),
        filename=job["filename"],
        revision=state["revision"],
        status=state["status"],
        approved_at=state.get("approved_at"),
        options={
            k: job["parameters"].get(k, False) for k in ("articles", "names", "refresh", "budget")
        },
        summary=totals(rows, state, job["progress"]),
        rows=[present(row, state) for row in rows if changed is None or row["row_id"] in changed],
    )


class SpecificationReview:
    """Решения защищены теми же правами и сроками, что и исходное задание."""

    def __init__(self, jobs, documents, catalog, settings):
        self.jobs, self.documents, self.catalog, self.settings = jobs, documents, catalog, settings

    async def load(self, job: dict) -> tuple[list[dict], dict]:
        """Старые задания сохраняют автоматические файлы, но не имеют проверенных версий меню."""
        validate_job(job, self.settings.spec_retention_hours)
        try:
            return await self.documents.registry(job), await self.documents.review_state(job)
        except FileNotFoundError:
            if not self.documents.auto_folder(job).is_dir():
                raise ReviewError("Срок хранения результата истёк", "expired") from None
            raise ReviewError(
                "Для выбора товаров загрузите спецификацию повторно. Прежние файлы доступны.",
                "legacy",
            ) from None

    @timed
    async def review(self, ident: UUID, owner: str) -> dict:
        """Возвращает последнюю опубликованную версию состояния документа."""
        job = await self.jobs.get(ident, owner)
        rows, state = await self.load(job)
        return response(job, rows, state)

    @timed
    async def change(self, ident: UUID, owner: str, request: dict) -> dict:
        """Сериализует проверку, пересчёт и публикацию для параллельных вкладок."""
        async with self.jobs.locked(ident, owner) as (job, connection):
            rows, state = await self.load(job)
            approval = request["action"] == "approve"
            if (
                approval
                and state["status"] == "approved"
                and request["revision"] in (state["revision"], state["approved_from"])
            ):
                return response(job, rows, state)
            if request["revision"] != state["revision"]:
                raise ReviewError(
                    "Документ уже изменён. Загружена последняя версия.",
                    "stale",
                    review=response(job, rows, state),
                )
            draft, suppliers = propose(rows, state, request)
            rules = None
            if not approval:
                rules = (
                    await self.catalog.supplier_rules(connection, suppliers) if suppliers else {}
                )
            ids = targets(rows, draft, suppliers, request, rules)
            offers, rules = (
                await self.catalog.commercial(ids, connection=connection, rules=rules)
                if ids
                else ({}, rules or {})
            )
            context = {**job["parameters"], "date": datetime.now(UTC).date()}
            for field in ("organization_guid", "contract_guid"):
                if context.get(field):
                    context[field] = UUID(context[field])
            context["edited_suppliers"] = suppliers
            context["quote_errors"] = {
                v["offer_id"]: v["quote_warning"]
                for row in rows
                for v in row["choices"]
                if v.get("quote_warning")
            }
            changed, deltas = recalculate(rows, state, draft, request, offers, rules, context)
            draft.update(revision=state["revision"] + 1, status="draft")
            for k in ("approved_at", "approved_from", "publication"):
                draft.pop(k, None)
            result = response(job, rows, draft, changed)
            if deltas:
                marker = fingerprint(
                    [ident, {k: v for k, v in request.items() if k != "confirmation"}, deltas]
                )
                if request.get("confirmation") != marker:
                    raise ReviewError(
                        "Условия изменились. Проверьте разницу перед подтверждением.",
                        "terms",
                        changes=deltas,
                        confirmation=marker,
                        summary=result["summary"],
                    )
            if approval:
                publication = uuid4()
                draft.update(
                    status="approved",
                    approved_at=datetime.now(UTC).isoformat(),
                    approved_from=state["revision"],
                    publication=str(publication),
                )
                doc = await self.documents.snapshot(job, rows, draft)
                if doc["pricing_summary"] != result["summary"]:
                    raise InvalidSelection("Суммы документа и выгрузки расходятся")
                await self.documents.results(
                    dict(job, lease_token=publication),
                    doc,
                    [row["excel_row"] for row in rows],
                    approved=True,
                )
                result = response(job, rows, draft, changed)
            validate_job(job, self.settings.spec_retention_hours)
            await self.documents.save_review(job, draft)
            return result
