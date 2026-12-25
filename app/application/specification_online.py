# app/application/specification_online.py
"""Один платный поиск на позицию, раздельные расчёты и решения по строкам."""

import asyncio
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from app.application.kimi_cards import verify
from app.application.kimi_meter import amounts, free, reservation
from app.application.kimi_port import KimiError, query
from app.application.seller_analysis import AnalysisSession, SellerAnalysis
from app.domain.catalog import fingerprint
from app.domain.specification_online import (
    SEARCH_RULES,
    cancel,
    document_link,
    first_web_run,
    now,
    pinned_choices,
    record,
    web_completed,
)
from app.domain.specification_quantities import PriceUnavailable, display, number
from app.domain.specification_review import InvalidSelection
from app.domain.specification_seller import check_product, quote

# Версия исходных ссылок не зависит от версии фильтра и разбора страницы.
FORMAT = "seller-search-5"
PAUSE = {"quota", "auth", "model", "not_configured", "rate", "timeout", "network", "invalid"}


def inputs(row, region):
    """Передаём только публичные поля и числовое количество. Заметки и Mapper остаются внутри."""
    amount = number(row.get("quantity"))
    return dict(
        name=row["name"],
        article=row.get("article") or None,
        brand=row.get("brand") or None,
        unit=row.get("unit") or None,
        quantity=display(amount) if amount and amount.as_tuple().exponent >= -16 else None,
        region=region,
    )


def cache_key(owner, model, payload, mode="responses_lite", *, legacy=False):
    """Страницы и тарифы проверяются отдельно для каждого количества той же потребности."""
    return fingerprint(
        [
            "seller-search-4" if legacy else FORMAT,
            owner,
            mode,
            model if mode == "responses_lite" else None,
            query(dict(payload, quantity=None), lite=mode == "responses_lite", legacy=legacy),
            payload["region"],
        ]
    )


def pause(web, reason, delay=0):
    web.update(
        status="paused",
        paused=reason,
        inflight=[],
        retry_at=(datetime.now(UTC) + timedelta(seconds=delay)).isoformat() if delay else None,
    )


class CheckedPages:
    """Общий снимок URL для разных количеств в одной проверке, включая недоступные сайты."""

    def __init__(self, client, pages):
        self.client, self.pages = client, pages

    async def page(self, url, region, metrics, *, fresh=False):
        key = (url, region)
        if key not in self.pages:
            self.pages[key] = asyncio.create_task(
                self.client.page(url, region, metrics, fresh=fresh)
            )
        return await self.pages[key]


class OnlinePricing:
    def __init__(self, jobs, documents, client, kimi, settings, models=None):
        self.analysis = SellerAnalysis(models) if models else None
        self.jobs, self.documents, self.client, self.kimi, self.s = (
            jobs,
            documents,
            client,
            kimi,
            settings,
        )

    def groups(self, job, rows, web):
        groups = {}
        for key, task in web["todo"].items():
            data = inputs(rows[int(key)], task["region"])
            digest = cache_key(job["actor"], self.s.kimi_model, data, self.s.kimi_search_mode)
            group = groups.setdefault(
                digest, dict(payload=data, items=[], digest=digest, quantities={})
            )
            group["items"].append((key, task))
            if data["quantity"]:
                group["quantities"][data["quantity"]] = None
        for group in groups.values():
            group["payload"]["quantity"] = " или ".join(group.pop("quantities")) or None
        return list(groups.values())

    async def plan(self, job, rows, state):
        """До HTTP сохраняем резерв. Сбой после отправки требует явного продолжения."""
        web = state["web"]
        mode = web.setdefault("search_mode", self.s.kimi_search_mode)
        if mode != self.s.kimi_search_mode:
            pause(web, "Режим Kimi изменён. Отмените оставшиеся позиции перед новым поиском")
            await self.documents.save_review(job, state)
            return []
        groups = self.groups(job, rows, web)
        metrics = web["metrics"]
        metrics.setdefault("unique_queries", len(groups))
        limit = state.setdefault("kimi_usage", dict(attempts=0, cost="0"))
        available = self.s.kimi_max_attempts - limit["attempts"]
        held = limit.setdefault("reserved", {})
        ceiling = Decimal(str(self.s.kimi_max_cost_usd))
        # Первый ответ подтверждает права аккаунта до запуска параллельной обработки.
        width = self.s.kimi_concurrency if metrics.get("requests") else 1
        batch = []
        for group in groups:
            if len(batch) >= width:
                break
            key = self.client.path("kimi", group["digest"])
            group["path"] = key
            group["cached"] = await asyncio.to_thread(self.client.get, key)
            if group["cached"] is None:
                # Сохраняем оплаченный кеш прежнего запроса даже после смены промпта.
                prior = cache_key(
                    job["actor"], self.s.kimi_model, group["payload"], mode, legacy=True
                )
                legacy_key = self.client.path("kimi", prior)
                group["cached"] = await asyncio.to_thread(self.client.get, legacy_key)
                if group["cached"] is not None:
                    group["cached_digest"] = prior
            group["unsafe"] = not self.kimi.safe_input(group["payload"])
            group["paid"] = not group["unsafe"] and group["cached"] is None
            if group["paid"]:
                reserve = reservation(self.s, mode, group["payload"])
                if available <= 0 or reserve > free(limit, ceiling):
                    # Позднее в очереди могут быть уже оплаченные ссылки.
                    continue
                group["reservation"] = str(uuid4())
                held[group["reservation"]] = str(reserve)
                available -= 1
                limit["attempts"] += 1
                metrics["attempts"] = metrics.get("attempts", 0) + 1
            batch.append(group)
        if not batch:
            pause(
                web,
                "Достигнут лимит расходов или запросов на документ. Доступны частичные результаты",
            )
        else:
            web["inflight"] = [g["digest"] for g in batch if g["paid"]]
        await self.documents.save_review(job, state)
        return batch

    async def lookup(self, group):
        if group["unsafe"]:
            raise KimiError(
                "unsafe", "В строке есть потенциально закрытые данные. Запрос не отправлен"
            )
        if group["cached"] is not None:
            return dict(group["cached"], metrics={"cache_hits": 1})
        result = await self.kimi.search(group["payload"])
        if (result["offers"] or not result["errors"]) and not result["metrics"].get("unknown_cost"):
            await asyncio.to_thread(
                self.client.put,
                group["path"],
                {
                    k: result[k]
                    for k in ("offers", "errors", "generation_error", "excluded")
                    if k in result
                },
                self.s.kimi_search_cache_hours,
            )
        return result

    async def process(self, job, rows, group):
        started = time.monotonic()
        metrics = Counter()
        reports = {}
        failure = None
        result = dict(offers=[], errors=[])
        try:
            result = await self.lookup(group)
            metrics.update(result["metrics"])
        except KimiError as exc:
            metrics.update(exc.metrics)
            failure = exc
            result = dict(offers=[], errors=[str(exc)])
        except Exception:
            failure = KimiError(
                "network", "Не удалось подтвердить ответ Kimi. Проверьте соединение"
            )
        metrics["search_seconds"] = round(time.monotonic() - started, 3)
        page_start = time.monotonic()
        status = metrics.pop("http_status", None)
        if status:
            metrics[f"http_{status}"] += 1
        if failure and failure.code in PAUSE:
            metrics["errors"] += 1
        else:
            pages = CheckedPages(self.client, {})
            session = AnalysisSession(self.analysis) if self.analysis else None
            for index, (key, task) in enumerate(group["items"]):
                report = dict(
                    metrics=Counter(),
                    errors=list(result["errors"]),
                    pages=[
                        dict(p, row_id=key, excluded=True, verified=False)
                        for p in result.get("excluded", [])
                    ],
                    row_id=key,
                    excel_row=rows[int(key)].get("excel_row"),
                    rules=SEARCH_RULES,
                    execution="unsafe"
                    if group["unsafe"]
                    else "shared"
                    if index
                    else ("cache" if group["cached"] is not None else "search"),
                    cache_hit=group["cached"] is not None,
                    source_hash=group.get("cached_digest", group["digest"]),
                    source_count=len(result.get("excluded", []))
                    + sum(len(hit.get("origins") or [hit]) for hit in result["offers"]),
                    generation_error=result.get("generation_error"),
                    provider="kimi",
                    search_mode=self.s.kimi_search_mode,
                    request_id=result.get("request_id") if not index else None,
                    model=self.s.kimi_model
                    if self.s.kimi_search_mode == "responses_lite"
                    else None,
                    query_hash=group["digest"],
                    checked_at=now(),
                )
                if index:
                    report["metrics"]["shared_queries"] += 1
                try:
                    choices = await verify(
                        pages,
                        job,
                        rows[int(key)],
                        task["region"],
                        result["offers"],
                        report,
                        analysis=session,
                    )
                except Exception:
                    report["errors"].append("Не удалось проверить предложение продавца")
                    choices = []
                verified = sum(v["verified"] for v in choices)
                report["metrics"]["found"] += sum(v.get("raw_price") is not None for v in choices)
                report["metrics"]["verified"] += verified
                if report["errors"]:
                    report["metrics"]["errors"] += 1
                reason = " · ".join(dict.fromkeys(report["errors"]))[:360]
                if not choices and not reason:
                    reason = "Подходящих предложений нет. " + (
                        next((p["reason"] for p in report["pages"] if p.get("reason")), None)
                        or "Поиск не вернул ссылок"
                    )
                elif not reason:
                    reason = (
                        "Цена и единица проверены на сайте"
                        if verified
                        else "Только для просмотра. " + choices[0]["reason"]
                    )
                status = (
                    ("partial" if choices else "error")
                    if report["errors"]
                    else ("found" if verified else "partial" if choices else "empty")
                )
                report.update(status=status, choices=choices, reason=reason)
                reports[key] = report
        metrics["processing_seconds"] = round(time.monotonic() - page_start, 3)
        metrics["seconds"] = round(time.monotonic() - started, 3)
        return reports, metrics, failure

    async def finish_web(self, conn, job, state):
        """Повтор после сбоя собирает только файлы из уже сохранённых наблюдений."""
        if first_web_run(job, state) and web_completed(state):
            web = state["web"]
            if web["total"] and all(
                state["online"].get(k, {}).get("status") == "error" for k in web["row_ids"]
            ):
                web["status"] = "failed"
                state["publication_error"] = "Интернет-поиск завершился ошибкой по всем позициям"
            else:
                try:
                    await self.documents.publish_automatic(job, state)
                except Exception:
                    # Ограничиваем сбои сериализации и записи конкретным документом.
                    # Отмена задачи (CancelledError) остаётся штатным прерыванием worker.
                    attempts = state.get("publication_attempts", 0) + 1
                    state["publication_attempts"] = attempts
                    if attempts < 3:
                        await self.documents.save_review(job, state)
                        return
                    web["status"] = "failed"
                    state["publication_error"] = "Не удалось сохранить итоговые файлы расчёта"
            if web["status"] == "failed":
                await self.documents.save_review(job, state)
        await self.jobs.mark_web(conn, job, False)

    async def publish(self, pair, group, results):
        reports, metrics, failure = results
        async with self.jobs.locked(*pair) as (job, conn):
            if job["status"] != "succeeded":
                return
            state = await self.documents.review_state(job)
            web = state.get("web", {})
            todo = web.get("todo", {})
            if state["status"] == "approved":
                return
            limit = state["kimi_usage"]
            uncertain = bool(metrics.get("unknown_cost")) or (
                failure and failure.code in ("timeout", "network")
            )
            if group.get("reservation") and not uncertain:
                limit["reserved"].pop(group["reservation"], None)
            search, model = amounts(metrics, self.s, self.s.kimi_search_mode)
            limit["cost"] = str(Decimal(limit["cost"]) + search + model)
            metrics["search_usd"] = float(search)
            metrics["tokens_usd"] = float(model)
            if uncertain:
                metrics["unknown_cost"] = 1
            if not all(todo.get(k) == t for k, t in group["items"]):
                # Отмена не возвращает деньги. Расход остаётся в лимите документа.
                await self.documents.save_review(job, state)
                return
            if group["paid"]:
                web["inflight"] = [k for k in web["inflight"] if k != group["digest"]]
                if (
                    not metrics.get("requests")
                    and failure
                    and failure.code in ("quota", "not_configured", "auth")
                ):
                    limit["attempts"] -= 1
                    web["metrics"]["attempts"] -= 1
            account = Counter(web["metrics"])
            account.update(metrics)
            web["metrics"] = dict(account)
            if failure and failure.code in PAUSE:
                hint = str(failure)
                if failure.code in ("timeout", "network"):
                    hint += ". Ответ не получен. Продолжение может повторно списать средства"
                if failure.retry_after:
                    hint += f". Продолжите через {failure.retry_after} с"
                remaining = web["inflight"]
                pause(web, hint, failure.retry_after)
                web["inflight"] = remaining
            else:
                for key, task in group["items"]:
                    report = reports[key]
                    # Отделяем результат выдачи от фактического меню с закреплённым выбором.
                    displayed = pinned_choices(state, key, report["choices"])
                    report["displayed"] = [
                        dict(offer_id=v["offer_id"], offer_version_id=v["offer_version_id"])
                        for v in displayed
                    ]
                    ranks = {v["offer_id"]: i for i, v in enumerate(displayed, 1)}
                    for page in report["pages"]:
                        page["display_rank"] = ranks.get(page.get("offer_id"))
                    filename = await self.documents.observation(job, key, task, report)
                    record(state, key, task, report, filename)
            await self.documents.save_review(job, state)
            if not todo and not web.get("inflight"):
                await self.finish_web(conn, job, state)
            elif web["status"] == "paused" and not web.get("inflight"):
                await self.jobs.mark_web(conn, job, False)

    async def step(self):
        async with self.jobs.web_dispatch() as acquired:
            if not acquired or not (pair := await self.jobs.pending_web()):
                await asyncio.to_thread(self.client.expire)
                return False
            async with self.jobs.locked(*pair) as (job, conn):
                expired = job["finished_at"] + timedelta(
                    hours=self.s.spec_retention_hours
                ) <= datetime.now(UTC)
                if job["status"] != "succeeded" or expired or job["parameters"].get("expired"):
                    await self.jobs.mark_web(conn, job, False)
                    return True
                state = await self.documents.review_state(job)
                web = state.get("web", {})
                if not web.get("todo"):
                    await self.finish_web(conn, job, state)
                    return True
                if state["status"] == "approved" or (
                    web.get("status") == "paused" and not web.get("inflight")
                ):
                    await self.jobs.mark_web(conn, job, False)
                    return True
                if (
                    web.get("provider") == "kimi"
                    and web.get("pipeline") != 2
                    and not web.get("inflight")
                ):
                    pause(web, "Задание создано до обновления поиска. Подтвердите продолжение.")
                    await self.documents.save_review(job, state)
                    await self.jobs.mark_web(conn, job, False)
                    return True
                if web.get("provider") != "kimi" or web.get("inflight"):
                    if web.get("provider") != "kimi":
                        cancel(state)
                    else:
                        pause(
                            web,
                            "Worker перезапущен во время запроса. Повтор может привести к списанию. Подтвердите продолжение",
                        )
                    await self.documents.save_review(job, state)
                    await self.jobs.mark_web(conn, job, False)
                    return True
                try:
                    rows = await self.documents.registry(job)
                except (OSError, ValueError, TypeError, KeyError):
                    pause(
                        web, "Не удалось открыть сохранённые позиции. Проверьте исходный документ"
                    )
                    await self.documents.save_review(job, state)
                    await self.jobs.mark_web(conn, job, False)
                    return True
                batch = await self.plan(job, rows, state)
                if not batch:
                    await self.jobs.mark_web(conn, job, False)
                    return True

            async def perform(group):
                result = await self.process(job, rows, group)
                await self.publish(pair, group, result)

            # Каждая группа публикуется независимо от более медленных сайтов.
            async with asyncio.TaskGroup() as pool:
                for group in batch:
                    pool.create_task(perform(group))
        return True

    async def recheck(self, job, row, previous, pages=None):
        """Перепроверяется только выбранная карточка. Второй платный поиск не нужен."""
        region = previous["search_region"]
        client = CheckedPages(self.client, {} if pages is None else pages)
        try:
            if document_link(previous.get("source_url")):
                raise PriceUnavailable("Документ вместо карточки продавца")
            if hit := previous.get("_kimi"):
                report = dict(metrics=Counter(), errors=[], pages=[])
                values = await verify(
                    client,
                    job,
                    row,
                    region,
                    [hit],
                    report,
                    fresh=True,
                    analysis=AnalysisSession(self.analysis) if self.analysis else None,
                )
            else:
                # Архивные документы содержат исходный URL и технический отпечаток.
                page = await client.page(previous["source_url"], region, Counter(), fresh=True)
                if page.get("non_product") or page.get("listing") or document_link(page["url"]):
                    raise PriceUnavailable("Не найдена карточка товара")
                values = []
                for tariff in page["tariffs"]:
                    try:
                        values.append(
                            quote(job, row, page, tariff, region, check_product(row, page))
                        )
                    except PriceUnavailable:
                        continue
            return next(
                v
                for v in values
                if v["offer_id"] == previous["offer_id"] and v["selectable"] and v.get("total")
            )
        except Exception:
            raise InvalidSelection(
                f"Строка {row['excel_row']} — тариф продавца не подтверждён. Повторите проверку или снимите цену."
            ) from None
