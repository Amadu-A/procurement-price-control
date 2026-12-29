# app/application/specification_pricing.py
"""Единый сценарий оценки спецификации для оператора и интеграций."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from uuid import UUID

from app.application.specification_name_matching import (
    SearchUnavailable,
    reuse_extraction,
    search_key,
)
from app.application.specification_prompts import CHECKPOINT_VERSION, PROMPT_VERSION
from app.application.specification_refresh import annotate
from app.application.timing import timed
from app.domain import currency
from app.domain.catalog import fingerprint
from app.domain.characteristics import dictionary
from app.domain.fiztech_pricing import requested_row, selection
from app.domain.kpsr_request import requested_mark
from app.domain.specification_article_codes import article, punctuation_hint, requested_codes
from app.domain.specification_article_matching import decide
from app.domain.specification_facts import FACTS_VERSION
from app.domain.specification_inputs import prepare
from app.domain.specification_prices import specification_costs
from app.domain.specification_profiles import clean_row
from app.domain.specification_requirements import source_requirements
from app.domain.specification_review import EMPTY
from app.domain.specification_selection import combine, name_input
from app.domain.specification_variants import compare, shortlist

LOCAL_SEARCH = "Векторный поиск недоступен. Использован локальный каталог"
CATALOG_FAILURE = "Поиск по наименованию выполнен не полностью. Сохранены проверенные варианты"


def matched_products(match):
    """Карточки, оценки и допустимые предложения одного технически подтверждённого изделия."""
    yield match[0], match[2], match[3] if len(match) > 3 else None
    if len(match) > 4:
        yield from match[4]


def offers_for_rows(matched, offers, assessments=None):
    """Передаёт штатному расчёту все подтверждённые варианты со своими условиями поставки."""
    assessments = dict(assessments or {})
    for k, match in matched.items():
        if len(match) > 5 and match[1] in {"article", "article_in_name"}:
            assessments[k] = {**match[5], **assessments.get(k, {})}
    return {
        k: [
            (offer | {"technical_match": assessments[k][str(offer["offer_id"])]})
            if str(offer["offer_id"]) in (assessments or {}).get(k, {})
            else offer
            for pid, _, allowed in matched_products(match)
            for offer in offers.get(pid, ())
            if allowed is None or str(offer["offer_id"]) in allowed
        ]
        for k, match in matched.items()
    }


def unmatched_reason(row, extraction):
    if comparison := extraction.get("comparison"):
        facts, problem = comparison["wanted"], comparison["problem"]
    else:
        facts, _, _, problem = source_requirements(row, extraction["verified"])
    if problem:
        return ("conflict" if problem.startswith("Противоречие") else "insufficient"), problem
    proposals = [(c, o) for c in extraction.get("candidates", []) for o in c["offers"]]
    identifiers = {
        f["name"]: f["value"]
        for f in facts
        if f["name"] in {"Марка", "Модель", "Марка кабеля", "Артикул"}
    }
    if identifiers and not any(
        set(o.get("confirmed_roles", ())) & {"mark", "model", "article", "cable_mark"}
        for _, o in proposals
    ):
        return (
            "insufficient",
            "В проверенных предложениях не подтверждено обозначение "
            + ", ".join(identifiers.values()),
        )
    if proposals:
        c, o = max(
            proposals,
            key=lambda pair: (
                "type" in pair[1].get("confirmed_roles", ()),
                len(pair[1].get("confirmed_roles", ())),
                bool(pair[1].get("evidence_sources")),
                -(len(pair[1].get("reasons", ()))),
            ),
        )
        if "type" in o.get("confirmed_roles", ()) and o["reasons"]:
            return o["match_status"], c["name"] + " — " + "; ".join(o["reasons"])
    designations = [
        f["value"]
        for f in facts
        if f["name"] in {"Марка", "Модель", "Марка кабеля", "Артикул", "Серия"}
    ]
    return "insufficient", "В проверенных предложениях не подтверждено изделие " + (
        ", ".join(designations) if designations else row["name"]
    )


class SpecificationPricing:
    def __init__(self, documents, catalog, names, vectors, jobs, settings, resolver=None):
        self.resolver = resolver
        self.documents, self.catalog, self.names, self.vectors = documents, catalog, names, vectors
        self.jobs, self.s = jobs, settings

    @timed
    async def exact(self, rows, features=None):
        queries = {}
        for row in rows:
            key = search_key(row)
            if key not in queries:
                queries[key] = requested_codes(row)
        codes = {key for query in queries.values() for keys in query.values() for key in keys}
        hits = await self.catalog.articles(codes)
        corrections = {
            code: hint
            for q in queries.values()
            for code in q["Article"]
            if not hits.get(code) and (hint := punctuation_hint(code))
        }
        hints = {k: hits[k] for k in corrections.values() if hits.get(k)}
        if pending := set(corrections.values()) - codes:
            try:
                hints.update(await self.catalog.articles(pending))
            except (SearchUnavailable, TimeoutError):
                # Сбой необязательной подсказки не отменяет подтверждённые коды пакета.
                pass
        ids = {pid for group in hits.values() for pid in group}
        cards = await self.catalog.cards(ids, structured=True) if ids else {}
        unique = {}
        result = {}
        for row in rows:
            key = search_key(row)
            k = str(row["row_id"])
            if key not in unique:
                props = features[k] if features else prepare(row, [])
                q = queries[key]
                props.setdefault("query", {})["articles"] = sorted(q["Article"] | q["Caption"])
                if "thermo" in props["query"]:
                    # Коммерческий допуск определяет матрица. Фиксируем, подтверждает ли
                    # артикул выбранную строку, не перенося цену соседней конфигурации.
                    requested = q["Article"]
                    candidates = {pid for code in requested for pid in hits.get(code, ())}
                    props["article_decision"]["matrix_products"] = sorted(candidates)
                    if row.get("article"):
                        self._check_matrix_code(row, props, candidates)
                    unique[key] = None
                    continue
                unique[key] = decide(row, hits, cards, props, q)
                decision = props["article_decision"]
                if hint := corrections.get(next(iter(q["Article"]), "")):
                    props["hint_products"] = sorted(hints.get(hint, ()))
                    props["query"]["punctuation_hint"] = hint
                    decision["summary"] += (
                        f" · Без внешней пунктуации — {hint}, только для проверки"
                    )
                if warning := row.get("article_warning"):
                    decision["summary"] = " · ".join(
                        filter(None, (decision.get("summary"), warning))
                    )
                props["article_candidates"] = props.pop("candidates", [])
            if unique[key]:
                result[k] = unique[key]
        return result

    @staticmethod
    def _check_matrix_code(row, props, candidates):
        model = props["query"]["thermo"].get("model")
        selected = props["configuration"]
        decision = props["article_decision"]
        if article(row["article"]) == article(model) or (selected and selected[0] in candidates):
            return
        reason = "Матрица не подтверждает артикул " + row["article"]
        decision.update(kind="insufficient", summary=reason)
        props["configuration"] = None
        for group in props["article_candidates"]:
            for check in group["offers"]:
                check.update(
                    accepted=False,
                    order_allowed=False,
                    requires_confirmation=True,
                    pricing_eligibility="excluded",
                    match_status="insufficient",
                )
                check["reasons"].append(reason)

    async def reuse_captions(self, rows, signature, cache):
        # Идентичность входа VLM общая для Excel и Mapper. Цены, договоры и выбор всегда новые.
        key = fingerprint(
            [
                signature,
                self.s.spec_vlm_model,
                self.s.spec_vlm_tokens,
                self.s.spec_vlm_batch,
                [(row["row_id"], search_key(row)) for row in rows],
            ]
        )
        if any(str(row["row_id"]) not in cache for row in rows):
            prior = await self.jobs.recent_extraction(key, self.s.spec_retention_hours)
            if prior:
                try:
                    snapshot = await self.documents.checkpoint({"id": prior})
                except (FileNotFoundError, ValueError):
                    # Ротация могла завершиться после чтения записи. Извлекаем обычным путём.
                    snapshot = {}
                if (
                    snapshot.get("extraction_version") == signature
                    and snapshot.get("caption_key") == key
                ):
                    reuse_extraction(rows, snapshot.get("features", {}), cache)
        return key

    @timed
    async def execute(self, job):
        day = currency.today()
        doc, indices, rows = await self.documents.load(job)
        rows = [clean_row(r) for r in rows]
        state = await self.documents.checkpoint(job)
        if "currency_snapshot" not in state:
            state["currency_snapshot"] = (
                await self.catalog.currency_snapshot(day)
                if hasattr(type(self.catalog), "currency_snapshot")
                else dict(day=day.isoformat(), rates={})
            )
            await self.documents.save_checkpoint(job, state)
        snapshot = state["currency_snapshot"]
        signature = [
            CHECKPOINT_VERSION,
            PROMPT_VERSION,
            dictionary().version,
            FACTS_VERSION,
            dictionary().revision,
        ]
        if state.get("extraction_version") != signature:
            for field in (
                "features",
                "semantic",
                "collection",
                "exact",
                "article_error",
                "caption_cache",
                "caption_calls",
            ):
                state.pop(field, None)
            state["extraction_version"] = signature
        options = job["parameters"] | {"refresh": False}
        state.pop("supplier_checks", None)
        total = len(rows)

        notices = {}
        search_mode = None

        def warning():
            return " · ".join(notices.values()) or None

        async def stage(name, processed=0, reading=None):
            await self.jobs.pulse(
                job,
                stage=name,
                processed=processed,
                total=total,
                warning=warning(),
                search_mode=search_mode,
                search_collection=reading,
            )

        async def persist():
            await self.documents.save_checkpoint(job, state)

        if not options["articles"]:
            rows = [dict(r, article="") for r in rows]
        groups = defaultdict(list)
        for row in rows:
            groups[search_key(row)].append(row)
        representatives = [group[0] for group in groups.values()]
        features_by_row = {
            str(row["row_id"]): str(group[0]["row_id"])
            for group in groups.values()
            for row in group
        }
        cache = state.setdefault("features", {})
        # У матричных термометров неполная модель не является артикулом.
        # Выбор по исполнению не должен зависеть от наличия VLM или векторного индекса.
        thermometer_queries = {
            str(r["row_id"]): q
            for r in representatives
            if (options["names"] or options["articles"]) and (q := requested_row(r))
        }
        if thermometer_queries:
            missing = {
                rep: q
                for rep, q in thermometer_queries.items()
                if "article_candidates" not in cache.get(rep, {})
            }
            found = await self.catalog.thermometers(missing) if missing else {}
            for r in representatives:
                rep = str(r["row_id"])
                if q := thermometer_queries.get(rep):
                    if rep not in cache or "article_candidates" not in cache[rep]:
                        data, selected = selection(r, q, found.get(rep, []))
                        data["article_candidates"] = data.pop("candidates")
                        cache[rep] = dict(data, configuration=selected)
            representatives = [
                r for r in representatives if str(r["row_id"]) not in thermometer_queries
            ]
        if options["names"] and representatives:

            async def extracted():
                await persist()
                await stage(
                    "Извлечение характеристик",
                    sum(rep in cache for rep in features_by_row.values()),
                )

            await stage("Извлечение характеристик")
            if job.get("kind") == "spec_pricing":
                state["caption_key"] = await self.reuse_captions(representatives, signature, cache)
            await self.names.extract(representatives, cache, extracted)
        else:
            for row in representatives:
                k = str(row["row_id"])
                if k not in cache:
                    prepared = prepare(row, [], names=False)
                    cache[k] = dict(
                        **prepared,
                        attempts=[],
                        status="extracted" if prepared["characteristics"] else "not_required",
                    )
        features = {k: cache[rep] for k, rep in features_by_row.items()}
        if self.resolver:
            await self.resolver.document(job, features)
        await stage("Поиск по артикулам")
        if "exact" not in state:
            try:
                state["exact"] = await self.exact(rows, features) if options["articles"] else {}
            except (SearchUnavailable, TimeoutError):
                if not options["names"]:
                    raise
                state.update(exact={}, article_error="Поиск по артикулам временно недоступен")
                for rep in thermometer_queries:
                    props = cache[rep]
                    row = next(r for r in rows if str(r["row_id"]) == rep)
                    if row.get("article"):
                        self._check_matrix_code(row, props, set())
                for row in representatives:
                    props = features[str(row["row_id"])]
                    props["article_decision"] = {
                        "kind": "unavailable",
                        "summary": state["article_error"],
                    }
            await persist()
        matched = dict(state["exact"])
        reasons = {}
        by_query = defaultdict(list)
        for r in rows:
            k = str(r["row_id"])
            if features_by_row[k] in thermometer_queries:
                matched.pop(k, None)
                if match := features[k]["configuration"]:
                    matched[k] = match
            if (
                options["articles"]
                and r["article"]
                and str(r["row_id"]) not in matched
                and not requested_mark(r["article"])
            ):
                reasons[r["row_id"]] = "Явный артикул не подтверждён"
            if options["names"] and r.get("name"):
                by_query[search_key(r)].append(r)
            else:
                combine(r, features[k], matched.get(k), [], None)
        if state.get("article_error"):
            notices["article"] = state["article_error"]
        targets = [groups[key][0] for key in by_query]
        if targets and options["names"]:
            try:
                collection, complete = await self.vectors.current()
            except (SearchUnavailable, TimeoutError):
                collection, complete = None, False
                notices["vector"] = LOCAL_SEARCH
            if collection and complete:
                # Инвентаризация учитывает чтение уже на этапе сверки модели.
                await stage("Проверка поискового индекса", reading=collection)
                try:
                    await self.vectors.verify(collection, await self.names.models.identity())
                except (SearchUnavailable, TimeoutError):
                    collection = None
                    notices["vector"] = LOCAL_SEARCH
            else:
                # Тестовая выборка не определяет доступность рабочего поиска.
                collection = None
                notices.setdefault("vector", "Нет полного индекса. Использован локальный каталог")
            search_mode = "semantic" if collection else "local"
            if "semantic" not in state or state.get("collection") != collection:
                # После переключения алиаса сохраняем факты, цены и проверку артикула,
                # но не смешиваем соседей из разных физических коллекций.
                state.update(collection=collection, semantic={})
            else:
                for k in list(state["semantic"]):
                    if cache[k].get("catalog_error") or (
                        collection and cache[k].get("vector_error")
                    ):
                        # Повторяем только неполные строки при возобновлении задания.
                        del state["semantic"][k]

            async def search_progress():
                pending = sum(
                    len(group)
                    for group in by_query.values()
                    if str(group[0]["row_id"]) not in state["semantic"]
                )
                await stage(
                    "Поиск по наименованиям", total - pending, collection if pending else None
                )

            await search_progress()
            for offset in range(0, len(targets), self.s.spec_embedding_batch):
                part = [
                    r
                    for r in targets[offset : offset + self.s.spec_embedding_batch]
                    if str(r["row_id"]) not in state["semantic"]
                ]
                if not part:
                    continue
                searches, inputs = [], {}
                for r in part:
                    k = str(r["row_id"])
                    search, inputs[k] = name_input(r, cache[k])
                    searches.append(search)
                try:
                    choices = await self.names.match(searches, inputs, collection)
                except (SearchUnavailable, TimeoutError):
                    choices = {}
                    for found in inputs.values():
                        found["catalog_error"] = True
                if any(found.get("vector_error") for found in inputs.values()):
                    # Один отказ переводит оставшиеся пакеты в локальный режим.
                    # Уже завершённые пакеты сохраняют фактические каналы поиска.
                    search_mode = "mixed" if state["semantic"] else "local"
                    notices["vector"] = (
                        "Векторный поиск прерван. Для оставшихся строк использован локальный каталог"
                        if search_mode == "mixed"
                        else LOCAL_SEARCH
                    )
                    collection = None
                if any(found.get("catalog_error") for found in inputs.values()):
                    notices["catalog"] = CATALOG_FAILURE
                for r in part:
                    k = str(r["row_id"])
                    props, found = cache[k], inputs[k]
                    if not collection:
                        found["vector_error"] = True
                    for field in (
                        "channels",
                        "expanded_groups",
                        "searched",
                        "vector_error",
                        "catalog_error",
                    ):
                        props.pop(field, None)
                        if field in found:
                            props[field] = found[field]
                    props.setdefault("query", {}).update(found.get("query", {}))
                    # Совместная проверка иногда дополняет решение по артикулу
                    # конфликтом. При смене индекса пересматриваем его заново.
                    if "original_article_decision" in props:
                        props["article_decision"] = props.pop("original_article_decision")
                    before = dict(props.get("article_decision") or {})
                    choices[k] = combine(
                        r, props, matched.get(k), found.get("candidates", []), choices.get(k)
                    )
                    if before and props["article_decision"] != before:
                        props["original_article_decision"] = before
                state["semantic"].update(
                    {str(r["row_id"]): choices.get(str(r["row_id"])) for r in part}
                )
                await persist()
                await search_progress()
            for key, group in by_query.items():
                k = str(groups[key][0]["row_id"])
                for r in group:
                    rk = str(r["row_id"])
                    if selected := state["semantic"].get(k):
                        matched[rk] = selected
                    else:
                        matched.pop(rk, None)
                    if k not in cache:
                        reasons[r["row_id"]] = "Извлечение обязательных признаков не подтверждено"
        ids = {pid for choice in matched.values() for pid, _, _ in matched_products(choice)}
        variants = {key: shortlist(v) for key, v in state.get("features", {}).items()}
        ids.update(pid for pairs in variants.values() for pid, _ in pairs)
        await stage("Расчёт по сохранённым ценам", total)
        offers, rules = await self.catalog.commercial(
            ids, snapshot=snapshot, target=options["comparison_currency"]
        )
        assessments = {
            k: {
                o["id"]: o
                for c in state.get("features", {}).get(rep, {}).get("candidates", [])
                for o in c["offers"]
                if o["accepted"]
            }
            for k, rep in features_by_row.items()
        }
        context = {
            **options,
            "date": date.fromisoformat(snapshot["day"]),
            "contract_guid": UUID(options["contract_guid"])
            if options.get("contract_guid")
            else None,
            "organization_guid": UUID(options["organization_guid"])
            if options.get("organization_guid")
            else None,
        }
        annotate(offers, rules, context)
        allowed_offers = offers_for_rows(matched, offers, assessments)
        summary, export_rows, main_total, reference_total, references = self.calculate(
            rows,
            doc,
            features_by_row,
            matched,
            allowed_offers,
            assessments,
            variants,
            offers,
            rules,
            context,
            reasons,
            warning(),
            signature,
            state,
        )
        await stage("Формирование результата", total)
        if export_rows:
            selected = await self.catalog.export_products(
                {(p["product_id"], p["offer_id"]) for p in export_rows}
            )
            origin = self.s.catalog_origin
            for price in export_rows:
                pid = price["product_id"]
                if fields := selected.get((pid, price["offer_id"])):
                    price.update(fields, product_card_url=f"{origin}/?product={pid}")
        doc["pricing_summary"] = dict(
            search_mode=search_mode,
            warning=warning(),
            budget=bool(options.get("budget")),
            reference_count=references,
            currency=options["comparison_currency"],
            main_total=str(main_total),
            reference_total=str(reference_total),
            budget_total=str(main_total + (reference_total if options.get("budget") else 0)),
        )
        summary.update(doc["pricing_summary"])
        doc["pricing_summary"]["currency_snapshot"] = snapshot
        summary.update(unpriced=total - summary["priced"], processed=total, stage="Завершено")
        pending = await self.documents.results(job, doc, indices)
        if options.get("web") and options.get("web_provider") == "kimi":
            summary["web_pending"] = bool(pending)
        if options["names"] and state.get("caption_key"):
            summary["caption_key"] = state["caption_key"]
        await self.jobs.finish(job, summary | {"result_path": str(job["lease_token"])})

    def calculate(
        self,
        rows,
        doc,
        features_by_row,
        matched,
        allowed_offers,
        assessments,
        variants,
        offers,
        rules,
        context,
        reasons,
        warning,
        signature,
        state,
    ):
        """Общий расчёт первоначального меню и его ревизий после уточнения цен."""
        options = context
        summary = dict(
            total=len(rows),
            by_article=0,
            by_name=0,
            priced=0,
            preliminary_priced=0,
            unknown_vat_priced=0,
            warning=warning,
            caption_calls=sum(
                not attempt.get("cached") and attempt["batch"][0] == int(k)
                for k, feature in state["features"].items()
                for attempt in feature["attempts"]
            ),
            caption_unique=len(state["features"]) if options["names"] else 0,
            caption_errors=sum(
                state["features"][k]["status"] == "error" for k in features_by_row.values()
            ),
        )
        costs = specification_costs(rows, {k: [k] for k in matched}, allowed_offers, rules, context)
        export_rows = []
        main_total = reference_total = Decimal(0)
        references = 0
        for r, item in zip(rows, doc["items"], strict=True):
            k = str(r["row_id"])
            price = {
                **EMPTY,
                "status": "not_found",
                "match_status": "insufficient",
                "unconfirmed_characteristics": [],
                "estimation_reasons": [],
                "is_estimated": False,
                "warnings": [],
                "discount_rule_ids": [],
                "unit_changed": False,
                "reason": reasons.get(r["row_id"])
                or warning
                or "Однозначное совпадение не подтверждено",
            }
            if k in matched:
                ident, method, score = matched[k][:3]
                summary["by_name" if method == "name" else "by_article"] += 1
                result, reason = costs[k]
                price.update(
                    product_id=ident,
                    match_method=method,
                    similarity_score=score,
                    status="no_price",
                    match_status="exact",
                    reason=reason,
                )
                if not result and (accepted := list(assessments.get(k, {}).values())):
                    best = min(
                        accepted,
                        key=lambda o: (
                            o["match_status"] != "exact",
                            len(o["unconfirmed_characteristics"]),
                        ),
                    )
                    price.update(
                        match_status=best["match_status"],
                        unconfirmed_characteristics=best["unconfirmed_characteristics"],
                    )
                    price["product_id"] = next(
                        pid
                        for pid, _, allowed in matched_products(matched[k])
                        if best["id"] in (allowed or [best["id"]])
                    )
                if result:
                    if len(matched[k]) > 4:
                        pid, score = next(
                            (pid, rank)
                            for pid, rank, allowed in matched_products(matched[k])
                            if allowed is None or result["offer_id"] in allowed
                        )
                        price.update(product_id=pid, similarity_score=score)
                    price.update(result, status="matched", reason=None)
                    if result["match_status"] == "preliminary":
                        active = {str(o["offer_id"]) for o in allowed_offers[k]}
                        for absent in assessments.get(k, {}).values():
                            if absent["match_status"] == "exact" and absent["id"] not in active:
                                price.setdefault("unpriced_exact_offers", []).append(
                                    {
                                        "offer_id": absent["id"],
                                        "reason": "Нет действующего коммерческого предложения",
                                    }
                                )
                        if absent_exact := price.get("unpriced_exact_offers"):
                            if any(o["offer_id"] not in active for o in absent_exact):
                                price["warnings"].append(
                                    "У точного товара отсутствует действующее предложение поставщика."
                                )
                    summary["priced"] += 1
                    summary["preliminary_priced"] += result["match_status"] == "preliminary"
                    summary["unknown_vat_priced"] += "unknown_vat" in result["estimation_reasons"]
                if price["product_id"]:
                    export_rows.append(price)
            representative = features_by_row.get(k, k)
            extraction = state.get("features", {}).get(representative, {})
            facts = extraction["characteristics"]
            attempt = (extraction["attempts"] or [{}])[-1]
            caption = dict(
                characteristics=facts,
                status=extraction["status"],
                facts_version=FACTS_VERSION,
                dictionary_version=signature[2],
                prompt_version=signature[1],
                **{
                    field: attempt.get(field)
                    for field in ("batch", "seconds", "finish", "raw", "failure")
                },
            )
            item["characteristic_extraction"] = {
                "article_stage": "disabled"
                if not options["articles"]
                else "matched"
                if k in state.get("exact", {})
                else reasons.get(r["row_id"]),
                "article_decision": extraction.get("article_decision"),
                "name_search": bool(extraction.get("searched")),
                "channels": extraction.get("channels", {}),
                "requirements": extraction.get("requirements", []),
                "vector_error": extraction.get("vector_error", False),
                "catalog_error": extraction.get("catalog_error", False),
                "country_hint": r.get("country_hint"),
                "profile": extraction.get("profile", {}),
                "dictionary_version": signature[2],
                "prompt_version": signature[1],
                "status": extraction.get("status")
                or ("error" if k in features_by_row and options["names"] else "not_required"),
                "caption": caption,
                "characteristics": facts,
                "search_characteristics": facts,
                "query": extraction.get("query", {}),
                "comparison": extraction["comparison"]
                if not (extraction.get("family") or extraction.get("profile"))
                else None,
                "evidence": extraction["verified"],
                "expanded_groups": extraction.get("expanded_groups", []),
                "reference_row_id": int(representative),
                **(
                    {
                        "attempts": extraction.get("attempts", []),
                        "candidates": extraction.get("candidates", []),
                    }
                    if representative == k
                    else {}
                ),
            }
            if price["status"] == "not_found" and extraction:
                if extraction.get("profile"):
                    price["reason"] = "Нет подтверждённых предложений в проверенной выборке"
                elif extraction["status"] == "error":
                    price["reason"] = "Не удалось подтвердить извлечение характеристик"
                elif extraction["status"] == "empty":
                    price["reason"] = "В исходной строке нет подтверждённых характеристик"
                elif extraction.get("candidates") is not None:
                    price["match_status"], price["reason"] = unmatched_reason(r, extraction)
            if price["status"] == "no_price" and price["match_method"] in {
                "article",
                "article_in_name",
            }:
                price["unpriced_match"] = {
                    "product_id": price["product_id"],
                    "reason": price["reason"],
                }
                decision = item["characteristic_extraction"].get("article_decision")
                if decision and price["reason"]:
                    item["characteristic_extraction"]["article_decision"] = {
                        **decision,
                        "summary": " · ".join(
                            filter(None, (decision.get("summary"), price["reason"]))
                        ),
                    }
            main_total += Decimal(price["total"] or 0)
            reference = compare(
                r,
                item,
                price,
                variants.get(representative, []),
                offers,
                allowed_offers.get(k, ()),
                rules,
                context,
                self.s.catalog_origin,
            )
            if (
                (extraction.get("profile") or extraction.get("requirements"))
                and price["status"] == "not_found"
                and price["variants"]
            ):
                close = price["variants"][0]
                if close["reasons"]:
                    price["reason"] = close.get("calculation_error") or " · ".join(
                        close["reasons"][:3]
                    )
            decision = extraction.get("article_decision") or {}
            if price["status"] == "not_found" and decision.get("kind") in {
                "conflict",
                "ambiguous",
                "insufficient",
                "invalid",
            }:
                price.update(
                    reason=decision["summary"],
                    match_status="conflict" if decision["kind"] == "conflict" else "insufficient",
                )
            if reference is not None:
                references += 1
                reference_total += reference
                if options.get("budget"):
                    summary["priced"] += 1
                    summary["unknown_vat_priced"] += "unknown_vat" in price["estimation_reasons"]
                    export_rows.append(price)
            if extraction.get("catalog_error"):
                price["search_warning"] = CATALOG_FAILURE
            elif extraction.get("vector_error"):
                price["search_warning"] = LOCAL_SEARCH
            elif state.get("article_error"):
                price["search_warning"] = state["article_error"]
            if price.get("search_warning") and price["status"] == "not_found":
                if price["match_status"] == "conflict" or price["variants"]:
                    price["reason"] = " · ".join(
                        filter(None, (price["search_warning"], price["reason"]))
                    )
                else:
                    price["reason"] = price["search_warning"]
            item["pricing"] = price
        return summary, export_rows, main_total, reference_total, references
