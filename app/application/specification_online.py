# app/application/specification_online.py
"""Независимая от локального расчёта проверка публичных предложений в существующем worker."""

import asyncio
import re
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from app.application import specification_web_prompts as prompts
from app.application.source_ports import SourceAccessError
from app.domain.characteristics import dictionary
from app.domain.specification_online import cancel, now, record
from app.domain.specification_profiles import norm, profile
from app.domain.specification_quantities import PriceUnavailable, unit
from app.domain.specification_review import InvalidSelection
from app.domain.specification_seller import check_product, queries, quote, unique
from app.domain.specification_variants import menu_order, relevance


def error_text(exc):
    if isinstance(exc, SourceAccessError):
        return str(exc)[:140]
    if status := getattr(getattr(exc, "response", None), "status_code", None):
        return f"HTTP {status}"
    return type(exc).__name__


def candidates(hits, seen):
    for hit in hits:
        url = hit["url"]
        if url in seen or re.search(
            r"(?i)://(?:www\.)?(?:youtube|rutube|wikipedia|dzen|vk)\.|/(?:blog|articles|news|video)/|\.(?:pdf|zip|xls[xm]?)$",
            url,
        ):
            continue
        seen.add(url)
        yield url


def redirect(card, row):
    """Переход из каталога допустим только при единственной однозначной ссылке того же сайта."""
    code = norm(row.get("article") or "")
    host = urlsplit(card["url"]).hostname
    result = {
        v["url"]
        for v in card.get("links", [])
        if urlsplit(v["url"]).hostname == host
        and (
            norm(v["name"]) == norm(row["name"])
            or code
            and re.search(r"(?<!\w)" + re.escape(code) + r"(?!\w)", norm(v["name"]))
        )
    }
    return result.pop() if len(result) == 1 else None


class OnlinePricing:
    def __init__(self, jobs, documents, client, models, settings):
        self.jobs, self.documents, self.client, self.models, self.s = (
            jobs,
            documents,
            client,
            models,
            settings,
        )
        self.vlm = asyncio.Semaphore(1)
        self.batch = {}
        self.batch_job = None

    async def lookup(self, query, region, metrics, run):
        """Один ответ на повторяющийся запрос внутри прохода, включая частичный сбой движков."""
        if not run:
            return await self.client.search(query, region, metrics)
        key = (run, region, query)
        if key in self.batch:
            metrics["shared_queries"] += 1
            return dict(await self.batch[key], shared=True)
        task = asyncio.create_task(self.client.search(query, region, metrics))
        self.batch[key] = task
        return await task

    async def prompt(self, system, schema, values, report):
        try:
            async with self.vlm:
                report["metrics"]["vlm"] += 1
                return await self.models.public_facts(system, schema, values)
        except Exception as exc:
            report["errors"].append(f"VLM {schema.__name__} — " + error_text(exc))
            return None

    async def clarify(self, card, report):
        fragments = card["fragments"]
        if (
            not fragments
            or card["conflicts"]
            or any(t.get("unit") and t["amount"] for t in card["tariffs"])
        ):
            return
        if not any(re.search(r"\d\s*(?:₽|руб|RUB)", s, re.I) for s in fragments):
            return
        answer = await self.prompt(
            prompts.EXTRACTION,
            prompts.Observations,
            dict(
                name=card["name"],
                fragments=dict(enumerate(fragments)),
                units=["шт.", "кг", "м", "упак.", "бухта"],
                fields=list(dictionary().roles.values())[:60],
            ),
            report,
        )
        if not answer:
            return
        for obj in [*answer.properties, *answer.tariffs]:
            if not (
                0 <= obj.fragment < len(fragments)
                and obj.quote
                and obj.quote in fragments[obj.fragment]
            ):
                report["errors"].append("VLM — отсутствует цитата")
                continue
            if isinstance(obj, prompts.Property):
                fact, issue = dictionary().fact(obj.name, obj.value, obj.unit)
                if issue or norm(obj.value) not in norm(obj.quote):
                    report["errors"].append("VLM — значение свойства не подтверждено")
                else:
                    card["properties"].append(dict(fact, quote=obj.quote, fragment=obj.fragment))
            else:
                if obj.crossed_out or obj.from_price or obj.conditional or obj.conditions:
                    continue
                q = norm(obj.quote)
                if (
                    not obj.unit
                    or obj.basis not in ("1", None)
                    or obj.pack
                    or not re.search(
                        r"(?:за|/)\s*(?:1\s*)?" + re.escape(norm(obj.unit).rstrip(".")) + r"(?!\w)",
                        q,
                    )
                ):
                    continue
                if not re.search(
                    r"(?<![\d.,])" + re.escape(norm(obj.amount)) + r"\s*(?:₽|руб|rub)", q
                ):
                    continue
                for tariff in card["tariffs"]:
                    if not tariff["unit"] and tariff["amount"] == obj.amount:
                        tariff.update(unit=unit(obj.unit), model_evidence=obj.quote)

    async def verify_page(self, job, row, card, region, report):
        await self.clarify(card, report)
        test = check_product(row, card)
        card["technical"] = test
        if (
            not test["accepted"]
            and test.get("unconfirmed_characteristics")
            and not test["conflicting_characteristics"]
        ):
            pairs = [
                dict(
                    id=str(n),
                    left=f["required_value"],
                    right=f["candidate_value"],
                    quote=card["name"],
                )
                for n, f in enumerate(test["unconfirmed_characteristics"])
                if f.get("candidate_value") and not re.search(r"\d", str(f))
            ]
            if pairs and (
                answer := await self.prompt(prompts.COMPARE, prompts.Comparison, pairs, report)
            ):
                card["advisory"] = [
                    p.model_dump() for p in answer.comparisons if p.id in {v["id"] for v in pairs}
                ]
        good = []
        for tariff in card["tariffs"]:
            try:
                good.append(quote(job, row, card, tariff, region, test))
            except PriceUnavailable as exc:
                tariff["rejection"] = str(exc)
        if not card["tariffs"]:
            card["reason"] = "Нет подтверждённой цены на странице"
        elif not good:
            card["reason"] = card["tariffs"][0].get("rejection")
        return good

    async def check(self, job, row, region, report, link):
        metrics = report["metrics"]
        start = time.monotonic()
        try:
            card = await self.client.page(link, region, metrics)
            if "target" in card:
                link = card["target"]
                card = await self.client.page(link, region, metrics)
            follow = redirect(card, row)
            card = dict(
                card,
                properties=list(card["properties"]),
                tariffs=[dict(t) for t in card["tariffs"]],
            )
            card.pop("links", None)
            report["pages"].append(card)
            values = await self.verify_page(job, row, card, region, report)
            card["seconds"] = round(time.monotonic() - start, 2)
            return values, follow
        except Exception as exc:
            reason = error_text(exc)
            report["pages"].append(dict(url=link, error=reason))
            report["errors"].append("Страница — " + reason)
            return [], None

    async def process(self, job, row, region, run=None):
        metrics = Counter()
        report = dict(
            region=region,
            started_at=now(),
            queries=[],
            pages=[],
            metrics=metrics,
            errors=[],
            choices=[],
            version=prompts.VERSION,
        )
        try:
            await self.find(job, row, region, report, run)
        except Exception as exc:
            report.update(status="error", reason="Проверка прервана. " + error_text(exc))
        report["finished_at"] = now()
        return report

    async def find(self, job, row, region, report, run):
        s = self.s
        queue = queries(row)
        if not queue:
            report.update(
                status="private", reason="Возможны данные объекта. Требуется проверка до отправки"
            )
            return
        if len(queue) > s.spec_web_queries:
            queue = [queue[0], queue[-1]][: s.spec_web_queries]
        tried = set()
        found = []
        rest = []
        for pos, q in enumerate(queue):
            if pos and pos < len(queue) - 1 and len(found) >= 3:
                continue
            t = time.monotonic()
            try:
                res = await self.lookup(q, region, report["metrics"], run)
            except Exception as exc:
                report["queries"].append(dict(query=q, error=error_text(exc)))
                report["errors"].append("SearXNG — " + error_text(exc))
                break
            report["queries"].append(dict(res, seconds=round(time.monotonic() - t, 2)))
            if res["errors"]:
                report["errors"].append("Сбой части движков SearXNG")
                if (
                    not res["results"]
                    and not any(x.get("results") for x in report["queries"])
                    and all(
                        any(
                            t in str(err).lower()
                            for t in (
                                "suspended",
                                "captcha",
                                "too many",
                                "access denied",
                                "http error",
                            )
                        )
                        for err in res["errors"]
                    )
                ):
                    break
            if (
                pos == 0
                and len(queue) < 3
                and len(row["name"]) > 72
                and not profile(row)
                and s.spec_web_queries == 3
            ):
                answer = await self.prompt(
                    prompts.QUERY, prompts.Alternatives, [row["name"]], report
                )
                if answer and answer.original_variant:
                    extra = answer.original_variant
                    if (
                        extra.startswith("купить ")
                        and set(re.findall(r"\w+", norm(extra)))
                        <= set(re.findall(r"\w+", norm(queue[0])))
                        and extra not in queue
                    ):
                        queue.insert(1, extra)
            urls = list(candidates(res["results"], tried))
            last = pos == len(queue) - 1
            if last:
                urls += rest
            room = s.spec_web_max_pages - len(report["pages"])
            if not last:
                room = max(
                    0,
                    min(
                        s.spec_web_first if pos == 0 else 2,
                        room - min(3, s.spec_web_max_pages // 2),
                    ),
                )
            while urls and room:
                batch = urls[: min(room, s.spec_web_first)]
                urls = urls[len(batch) :]
                checked = await asyncio.gather(
                    *(self.check(job, row, region, report, url) for url in batch)
                )
                for values, follow in checked:
                    found.extend(values)
                    if follow and follow not in tried:
                        tried.add(follow)
                        urls.insert(0, follow)
                room -= len(batch)
                if len(found) >= 3:
                    break
            rest = urls + rest
        matches = list(unique(found, row["choices"]))
        choices = menu_order(matches, None)
        rejected = [
            c
            for c in report["pages"]
            if c.get("name")
            and c.get("technical")
            and not c.get("conflicts")
            and "type" in c["technical"].get("confirmed_roles", [])
        ]
        if rejected:
            c = max(rejected, key=lambda v: relevance(v["technical"]))
            report["nearest"] = dict(
                name=c["name"],
                url=c["url"],
                seller=c["seller"],
                checked_at=c["checked_at"],
                reason=c.get("reason"),
                tariff=next(iter(c["tariffs"]), None),
            )
        limited = len(report["pages"]) >= s.spec_web_max_pages
        reason = (
            "Лучшие среди проверенных предложений"
            if choices
            else "Исчерпан лимит карточек"
            if limited
            else "Нет применимой цены в проверенных карточках"
            if rejected
            else "Проверка части сайтов недоступна"
            if report["pages"] and report["errors"]
            else "Ошибка SearXNG или ограничения движков"
            if report["errors"]
            else "Подходящих результатов в выдаче нет"
        )
        report.update(
            status=("partial" if choices else "error")
            if report["errors"]
            else "found"
            if choices
            else "empty",
            choices=choices,
            limited=limited,
            reason=reason,
        )

    async def step(self):
        if not (pair := await self.jobs.pending_web()):
            self.batch.clear()
            await asyncio.to_thread(self.client.expire)
            return False
        async with self.jobs.locked(*pair) as (job, conn):
            if job["parameters"].get("expired") or job["finished_at"] + timedelta(
                hours=self.s.spec_retention_hours
            ) <= datetime.now(UTC):
                await self.jobs.mark_web(conn, job, False)
                return True
            state = await self.documents.review_state(job)
            work = state.get("web", {}).get("todo", {})
            if not self.s.spec_web_enabled or state["status"] == "approved" or not work:
                if work and state["status"] != "approved":
                    cancel(state)
                    await self.documents.save_review(job, state)
                await self.jobs.mark_web(conn, job, False)
                return True
            rows = await self.documents.registry(job)
            tasks = list(work.items())[: self.s.spec_web_concurrency]
            if job["id"] != self.batch_job:
                self.batch.clear()
                self.batch_job = job["id"]
            active = {v["run"] for v in work.values()}
            self.batch = {k: v for k, v in self.batch.items() if k[0] in active}
        # Ожидание сети не удерживает транзакцию и не мешает редактированию.
        reports = await asyncio.gather(
            *(self.process(job, rows[int(k)], task["region"], task["run"]) for k, task in tasks)
        )
        async with self.jobs.locked(*pair) as (job, conn):
            state = await self.documents.review_state(job)
            todo = state.get("web", {}).get("todo", {})
            if state["status"] == "approved":
                return True
            for (k, task), report in zip(tasks, reports, strict=True):
                if todo.get(k) != task:
                    continue
                filename = await self.documents.observation(job, k, task, report)
                record(state, k, task, report, filename)
            await self.documents.save_review(job, state)
            if not todo:
                self.batch.clear()
                await self.jobs.mark_web(conn, job, False)
        return True

    async def recheck(self, job, row, previous):
        """Перепроверяется только выбранный URL из наблюдения. Другие модификации не подставляются."""
        report = dict(metrics=Counter(), errors=[])
        try:
            region = previous["search_region"]
            page = await self.client.page(
                previous["source_url"], region, report["metrics"], fresh=True, allow_render=False
            )
            choices = await self.verify_page(job, row, page, region, report)
            choice = next(v for v in choices if v["offer_id"] == previous["offer_id"])
        except Exception as exc:
            raise InvalidSelection(
                f"Строка {row['excel_row']} — тариф продавца не подтверждён ({error_text(exc)}). Повторите проверку или снимите цену."
            ) from None
        return choice
