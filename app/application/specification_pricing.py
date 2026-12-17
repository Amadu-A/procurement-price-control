# app/application/specification_pricing.py
"""Единый сценарий оценки спецификации для оператора и интеграций."""

from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from app.application.specification_name_matching import SearchUnavailable, search_key
from app.application.specification_prompts import CHECKPOINT_VERSION, PROMPT_VERSION
from app.application.specification_refresh import annotate, channel, request_price
from app.application.timing import timed
from app.domain.characteristics import dictionary
from app.domain.kpsr_request import requested_mark
from app.domain.specification_article_matching import article, exact_match, possible_codes
from app.domain.specification_facts import FACTS_VERSION
from app.domain.specification_inputs import prepare
from app.domain.specification_prices import specification_costs
from app.domain.specification_profiles import clean_row, profile
from app.domain.specification_requirements import source_requirements
from app.domain.specification_review import EMPTY, local_menu
from app.domain.specification_variants import compare, shortlist
from app.domain.structured_matching import article_options, evaluate
from app.domain.valve_requirements import requested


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
            assessments[k] = match[5]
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
    def __init__(self, documents, catalog, names, vectors, jobs, refresh, settings):
        self.documents, self.catalog, self.names, self.vectors = documents, catalog, names, vectors
        self.jobs, self.refresh, self.s = jobs, refresh, settings

    @timed
    async def exact(self, rows, features=None):
        def inputs(r):
            return (
                features[str(r["row_id"])]
                if features
                else {"profile": profile(r), "article_options": requested(r)}
            )

        codes = set()
        for r in rows:
            direct = {article(r["article"])} if r["article"] else possible_codes(r["name"])
            codes.update(direct)
            if features:
                inputs(r)["query"] = {"articles": sorted(direct)}
        hits = await self.catalog.articles(codes)
        ids = {v for group in hits.values() for v in group}
        cards = (
            await self.catalog.cards(ids, structured=True)
            if any(inputs(r)["article_options"] or inputs(r)["profile"] for r in rows)
            else await self.catalog.cards(ids)
        )
        result = {}
        for r in rows:
            if not (ident := exact_match(r, hits, cards, inputs(r) if features else None)):
                continue
            match = [ident, "article" if r["article"] else "article_in_name", None]
            if inputs(r)["profile"] and cards[ident].get("offer_facts"):
                choice, report = evaluate(r, inputs(r), [(ident, None)], cards)
                if not choice:
                    continue
                allowed = {v["id"]: v for v in report[0]["offers"] if v["accepted"]}
                match.extend([list(allowed), [], allowed])
            elif (options := inputs(r)["article_options"]) and cards[ident].get("offer_facts"):
                selected = article_options(r, cards[ident], options)
                if not selected:
                    continue
                match.extend([list(selected), [], selected])
            result[str(r["row_id"])] = match
        return result

    @timed
    async def execute(self, job):
        doc, indices, rows = await self.documents.load(job)
        rows = [clean_row(r) for r in rows]
        state = await self.documents.checkpoint(job)
        signature = [CHECKPOINT_VERSION, PROMPT_VERSION, dictionary().version, FACTS_VERSION]
        if state.get("extraction_version") != signature:
            for field in (
                "features",
                "semantic",
                "collection",
                "exact",
                "caption_cache",
                "caption_calls",
            ):
                state.pop(field, None)
            state["extraction_version"] = signature
        options = job["parameters"]
        total = len(rows)

        async def stage(name, processed=0):
            await self.jobs.pulse(job, stage=name, processed=processed, total=total)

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
        if options["names"]:

            async def extracted():
                await persist()
                await stage(
                    "Извлечение характеристик",
                    sum(rep in cache for rep in features_by_row.values()),
                )

            await stage("Извлечение характеристик")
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
        await stage("Поиск по артикулам")
        if "exact" not in state:
            state["exact"] = await self.exact(rows, features) if options["articles"] else {}
            await persist()
        matched = dict(state["exact"])
        retry = set()
        if matched and options["names"]:
            pids = {v[0] for v in matched.values()}
            existing, agreements = await self.catalog.commercial(pids)
            context = {**options, "date": datetime.now(UTC).date(), "quote_errors": {}}
            for field in ("organization_guid", "contract_guid"):
                if context.get(field):
                    context[field] = UUID(str(context[field]))
            first = specification_costs(
                rows,
                {k: [k] for k in matched},
                offers_for_rows(matched, existing),
                agreements,
                context,
            )
            for k, (price, _) in first.items():
                if not price or price.get("pack_size") or features[k]["profile"]:
                    retry.add(k)
        reasons = {}
        by_query = defaultdict(list)
        for r in rows:
            if str(r["row_id"]) in matched and str(r["row_id"]) not in retry:
                continue
            if (
                options["articles"]
                and r["article"]
                and str(r["row_id"]) not in matched
                and not requested_mark(r["article"])
            ):
                reasons[r["row_id"]] = "Явный артикул не подтверждён"
            if options["names"]:
                by_query[search_key(r)].append(r)
        warning = None
        targets = [groups[key][0] for key in by_query]
        if targets and options["names"]:
            try:
                collection, complete = await self.vectors.current()
                if not complete:
                    warning = (
                        "Поиск по неполному тестовому индексу"
                        if collection
                        else "Индекс для поиска по наименованию ещё не построен"
                    )
                if collection:
                    await self.vectors.verify(collection, await self.names.models.identity())
            except (SearchUnavailable, TimeoutError):
                collection = None
                warning = "Векторный поиск недоступен. Использован локальный каталог"
            await stage("Поиск по наименованиям", len(matched))
            if "semantic" not in state or state.get("collection") != collection:
                state.update(collection=collection, semantic={})
            for offset in range(0, len(targets), self.s.spec_embedding_batch):
                part = [
                    r
                    for r in targets[offset : offset + self.s.spec_embedding_batch]
                    if str(r["row_id"]) not in state["semantic"]
                ]
                choices = await self.names.match(part, cache, collection)
                if any(cache.get(str(r["row_id"]), {}).get("vector_error") for r in part):
                    warning = "Векторный поиск недоступен. Использован локальный каталог"
                state["semantic"].update(
                    {str(r["row_id"]): choices.get(str(r["row_id"])) for r in part}
                )
                await persist()
            for key, group in by_query.items():
                k = str(groups[key][0]["row_id"])
                for r in group:
                    if selected := state["semantic"].get(k):
                        rk = str(r["row_id"])
                        if rk in matched:
                            base = matched[rk]
                            checks = {
                                o["id"]: o
                                for c in cache[k].get("candidates", [])
                                for o in c["offers"]
                                if o["accepted"]
                            }
                            if len(base) > 5:
                                checks.update(base[5])
                            extra = [p for p in matched_products(selected) if p[0] != base[0]]
                            if extra:
                                matched[rk] = [
                                    *base[:3],
                                    base[3] if len(base) > 3 else None,
                                    extra,
                                    checks,
                                ]
                        else:
                            matched[rk] = selected
                    elif k not in cache:
                        reasons[r["row_id"]] = "Извлечение обязательных признаков не подтверждено"
        ids = {pid for choice in matched.values() for pid, _, _ in matched_products(choice)}
        variants = {key: shortlist(v) for key, v in state.get("features", {}).items()}
        ids.update(pid for pairs in variants.values() for pid, _ in pairs)
        await stage("Уточнение цен", 0)
        offers, rules = await self.catalog.commercial(ids)
        assessments = {
            k: {
                o["id"]: o
                for c in state.get("features", {}).get(rep, {}).get("candidates", [])
                for o in c["offers"]
                if o["accepted"]
            }
            for k, rep in features_by_row.items()
        }
        checks = state.setdefault("supplier_checks", {})
        while True:
            quote_errors = {}
            context = {
                **options,
                "date": datetime.now(UTC).date(),
                "quote_errors": quote_errors,
                "contract_guid": UUID(options["contract_guid"])
                if options.get("contract_guid")
                else None,
                "organization_guid": UUID(options["organization_guid"])
                if options.get("organization_guid")
                else None,
            }
            annotate(offers, rules, context, checks)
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
                warning,
                signature,
                state,
            )
            targets = {}
            if options["refresh"]:
                available = {str(o["offer_id"]): o for group in offers.values() for o in group}
                for item in doc["items"]:
                    price = item["pricing"]
                    for candidate in local_menu(price["variants"], price["offer_id"]):
                        offer = available[candidate["offer_id"]]
                        if (key := channel(offer, context)) and key not in checks:
                            targets[key] = offer
            if not targets:
                break
            # Пересчёт может изменить порядок или вернуть ранее отсутствовавший тариф.
            # Каждый проход добавляет ещё не проверенные ключи из конечного набора.
            expected = len(checks) + len(targets)
            for key, offer in targets.items():
                await self.jobs.pulse(
                    job, stage="Уточнение цен поставщиков", processed=len(checks), total=expected
                )
                checks[key] = await request_price(self.refresh, job, offer, key, "initial")
                if len(checks) % 10 == 0:
                    await persist()
            await persist()
            offers, rules = await self.catalog.commercial(ids)
        await stage("Формирование результата")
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
            budget=bool(options.get("budget")),
            reference_count=references,
            currency=options["comparison_currency"],
            main_total=str(main_total),
            reference_total=str(reference_total),
            budget_total=str(main_total + (reference_total if options.get("budget") else 0)),
        )
        summary.update(doc["pricing_summary"])
        summary.update(unpriced=total - summary["priced"], processed=total, stage="Завершено")
        await self.documents.results(job, doc, indices)
        if options.get("web") and self.s.spec_web_enabled:
            summary["web_pending"] = True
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
        checks = state["supplier_checks"]
        summary = dict(
            total=len(rows),
            by_article=0,
            by_name=0,
            priced=0,
            preliminary_priced=0,
            unknown_vat_priced=0,
            warning=warning,
            caption_calls=sum(
                attempt["batch"][0] == int(k)
                for k, feature in state["features"].items()
                for attempt in feature["attempts"]
            ),
            caption_unique=len(state["features"]) if options["names"] else 0,
            caption_errors=sum(
                state["features"][k]["status"] == "error" for k in features_by_row.values()
            ),
            quotes_checked=len(checks),
            quote_errors=sum(bool(v.get("error")) for v in checks.values()),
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
                    if price["product_id"] != ident:
                        price["match_method"] = "name"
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
                "name_search": bool(extraction.get("searched")),
                "channels": extraction.get("channels", {}),
                "requirements": extraction.get("requirements", []),
                "vector_error": extraction.get("vector_error", False),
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
            if reference is not None:
                references += 1
                reference_total += reference
                if options.get("budget"):
                    summary["priced"] += 1
                    summary["unknown_vat_priced"] += "unknown_vat" in price["estimation_reasons"]
                    export_rows.append(price)
            item["pricing"] = price
        return summary, export_rows, main_total, reference_total, references
