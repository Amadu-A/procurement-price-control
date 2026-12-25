# app/application/specification_review.py
"""Проверка ревизии и коммерческих условий для подтверждения расчёта без оформления заказа."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

from app.application.specification_refresh import annotate
from app.application.timing import timed
from app.domain import currency
from app.domain.catalog import fingerprint
from app.domain.specification_online import cancel, display_job, schedule
from app.domain.specification_recalculation import differences, propose, recalculate, targets
from app.domain.specification_review import InvalidSelection, current, present, totals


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
        web=display_job(state),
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

    def __init__(self, jobs, documents, catalog, settings, online=None):
        self.online = online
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

    async def internet(self, ident, owner, payload):
        async with self.jobs.locked(ident, owner) as (job, conn):
            rows, state = await self.load(job)
            if payload["revision"] != state["revision"]:
                raise ReviewError("Обновите документ", "stale", review=response(job, rows, state))
            if state["status"] == "approved":
                raise InvalidSelection("Утверждённая версия зафиксирована")
            if payload["action"] == "cancel":
                cancel(state)
            elif payload["action"] == "resume":
                web = state.get("web", {})
                if (
                    web.get("status") != "paused"
                    or web.get("provider") != "kimi"
                    or not web.get("todo")
                ):
                    raise InvalidSelection("Нет приостановленного поиска Kimi")
                if web.get("inflight"):
                    raise InvalidSelection("Дождитесь завершения уже отправленных запросов")
                if web.get("retry_at") and datetime.fromisoformat(web["retry_at"]) > datetime.now(
                    UTC
                ):
                    raise InvalidSelection("Дождитесь окончания паузы Kimi")
                web.update(status="running", paused=None, inflight=[], retry_at=None, pipeline=2)
            else:
                key = payload.get("row_id")
                if key is None and not (payload.get("web") or job["parameters"].get("web")):
                    raise InvalidSelection("Включите поиск в интернете или укажите одну строку")
                if key is not None and not any(r["row_id"] == key for r in rows):
                    raise InvalidSelection("Нет такой строки")
                if state.get("web", {}).get("todo"):
                    raise InvalidSelection("Поиск уже выполняется")
                state["budget"] = bool(job["parameters"].get("budget"))
                schedule(
                    rows,
                    state,
                    "all"
                    if job.get("actor") == "1c"
                    else payload.get("mode")
                    or state.get("web", {}).get("mode")
                    or job["parameters"].get("web_mode", "all"),
                    payload.get("region") or self.settings.spec_web_region,
                    key,
                )
            state["revision"] += 1
            await self.jobs.mark_web(conn, job, state.get("web", {}).get("status") == "running")
            await self.documents.save_review(job, state)
            return response(job, rows, state)

    async def check_pages(self, job, rows, state, draft):
        changes = []
        pages = {}

        async def verify(row):
            key = row["row_id"]
            old = current(row, state)
            p = old["price"]
            new = await self.online.recheck(job, row, p, pages)
            delta = differences(p, new)
            delta.pop("offer_version_id", None)
            for field in (
                "region",
                "availability",
                "pricing_eligibility",
                "match_status",
                "differences",
            ):
                if p.get(field) != new.get(field):
                    delta[field] = [p.get(field), new.get(field)]
            if delta:
                changes.append(dict(row_id=key, excel_row=row["excel_row"], fields=delta))
            draft["updates"][key] = dict(source=old["source"], price=new)
            options = draft["online"][key]
            options["choices"] = [
                new if v["offer_id"] == new["offer_id"] else v for v in options["choices"]
            ]

        selected = [r for r in rows if current(r, state)["price"].get("source_type") == "web"]
        if not selected:
            return []
        try:
            async with asyncio.timeout(65):
                await asyncio.gather(*(verify(row) for row in selected))
        except TimeoutError:
            raise InvalidSelection(
                "Проверка продавцов не завершена. Повторите утверждение"
            ) from None
        return sorted(changes, key=lambda v: v["excel_row"])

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
            if state["status"] == "approved":
                raise InvalidSelection("Утверждённая версия зафиксирована")
            if approval and state.get("web"):
                if state["web"]["todo"] and not request.get("finish_web"):
                    raise ReviewError(
                        "Дождитесь поиска или завершите с текущими результатами", "running"
                    )
                count = sum(present(r, state)["needs_source"] for r in rows)
                if count and not request.get("keep_suggested"):
                    raise ReviewError(
                        "Выберите источник или оставьте предложенные варианты",
                        "sources",
                        count=count,
                    )
            draft, suppliers = propose(rows, state, request)
            if approval and draft.get("web"):
                cancel(draft)
                page_changes = await self.check_pages(job, rows, state, draft)
            else:
                page_changes = []
            rules = None
            if not approval:
                rules = (
                    await self.catalog.supplier_rules(connection, suppliers) if suppliers else {}
                )
            ids = targets(rows, draft, suppliers, request, rules)
            snapshot = state.get("currency_snapshot")
            fixed = (
                dict(snapshot=snapshot, target=job["parameters"]["comparison_currency"])
                if snapshot
                else {}
            )
            offers, rules = (
                await self.catalog.commercial(ids, connection=connection, rules=rules, **fixed)
                if ids
                else ({}, rules or {})
            )
            context = {
                **job["parameters"],
                "date": date.fromisoformat(snapshot["day"]) if snapshot else currency.today(),
            }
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
            annotate(offers, rules, context)
            changed, deltas = recalculate(rows, state, draft, request, offers, rules, context)
            deltas.extend(page_changes)
            changed.update(v["row_id"] for v in page_changes)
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
                    display_version=1,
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
                if draft.get("web"):
                    await self.jobs.mark_web(connection, job, False)
                result = response(job, rows, draft, None if draft.get("web") else changed)
            validate_job(job, self.settings.spec_retention_hours)
            await self.documents.save_review(job, draft)
            return result
