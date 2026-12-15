# app/application/specification_pricing.py
"""Единый сценарий оценки спецификации для оператора и интеграций."""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from app.application.specification_name_matching import SearchUnavailable, search_key
from app.application.specification_prompts import CHECKPOINT_VERSION, PROMPT_VERSION
from app.application.timing import timed
from app.domain.characteristics import dictionary
from app.domain.kpsr_request import requested_mark
from app.domain.specification_article_matching import article, exact_match, possible_codes
from app.domain.specification_prices import specification_costs
from app.domain.specification_requirements import source_requirements
from app.domain.specification_variants import compare, shortlist
from app.domain.structured_matching import article_options
from app.domain.valve_requirements import requested

EMPTY = dict.fromkeys(
    (
        "product_id",
        "product_name",
        "product_article",
        "product_mpn",
        "product_card_url",
        "supplier_id",
        "supplier_name",
        "offer_id",
        "offer_version_id",
        "contract_price",
        "retail_price",
        "discount_percent",
        "discount_base_total",
        "purchase_price",
        "total",
        "currency",
        "price_date",
        "price_type",
        "source_url",
        "source_description",
        "similarity_score",
        "match_method",
        "supplier_unit",
        "supplier_quantity",
        "pack_size",
        "actual_quantity",
        "excess_quantity",
        "quantity_note",
        "source_field",
        "source_type",
        "vat_basis",
        "vat_rate",
        "source_vat_mode",
        "retail_vat_basis",
        "retail_vat_rate",
        "vat_comparable",
    )
)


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
    async def exact(self, rows):
        codes = set()
        for r in rows:
            if r["article"]:
                codes.add(article(r["article"]))
            else:
                codes.update(possible_codes(r["name"]))
        hits = await self.catalog.articles(codes)
        ids = {v for group in hits.values() for v in group}
        cards = (
            await self.catalog.cards(ids, structured=True)
            if any(requested(r) for r in rows)
            else await self.catalog.cards(ids)
        )
        result = {}
        for r in rows:
            if not (ident := exact_match(r, hits, cards)):
                continue
            match = [ident, "article" if r["article"] else "article_in_name", None]
            if (options := requested(r)) and cards[ident].get("offer_facts"):
                selected = article_options(r, cards[ident], options)
                if not selected:
                    continue
                match.extend([list(selected), [], selected])
            result[str(r["row_id"])] = match
        return result

    @timed
    async def execute(self, job):
        doc, indices, rows = await self.documents.load(job)
        state = await self.documents.checkpoint(job)
        signature = [CHECKPOINT_VERSION, PROMPT_VERSION, dictionary().version]
        if state.get("extraction_version") != signature:
            for field in ("features", "semantic", "collection", "exact"):
                state.pop(field, None)
            state["extraction_version"] = signature
        options = job["parameters"]
        total = len(rows)

        async def stage(name, processed=0):
            await self.jobs.pulse(job, stage=name, processed=processed, total=total)

        async def persist():
            await self.documents.save_checkpoint(job, state)

        await stage("Поиск по артикулам")
        if "exact" not in state:
            state["exact"] = await self.exact(rows) if options["articles"] else {}
            await persist()
        matched = dict(state["exact"])
        reasons = {}
        by_query = defaultdict(list)
        for r in rows:
            if str(r["row_id"]) in matched:
                continue
            if r["article"] and not requested_mark(r["article"]):
                reasons[r["row_id"]] = "Явный артикул не подтверждён"
            else:
                by_query[search_key(r)].append(r)
        warning = None
        targets = [group[0] for group in by_query.values()]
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
                    await stage("Извлечение характеристик", len(matched))
                    cache = state.setdefault("features", {})

                    async def extracted():
                        await persist()
                        await stage(
                            "Извлечение характеристик",
                            sum(
                                len(group)
                                for group in by_query.values()
                                if str(group[0]["row_id"]) in cache
                            ),
                        )

                    await self.names.extract(targets, cache, extracted)
                    await stage("Поиск по наименованиям", len(matched))
                    if state.get("collection") != collection:
                        state.update(collection=collection, semantic={})
                    for offset in range(0, len(targets), self.s.spec_embedding_batch):
                        part = [
                            r
                            for r in targets[offset : offset + self.s.spec_embedding_batch]
                            if str(r["row_id"]) not in state["semantic"]
                        ]
                        choices = await self.names.match(part, cache, collection)
                        state["semantic"].update(
                            {str(r["row_id"]): choices.get(str(r["row_id"])) for r in part}
                        )
                        await persist()
                    for group in by_query.values():
                        k = str(group[0]["row_id"])
                        for r in group:
                            if selected := state["semantic"].get(k):
                                matched[str(r["row_id"])] = selected
                            elif k not in cache:
                                reasons[r["row_id"]] = (
                                    "Извлечение обязательных признаков не подтверждено"
                                )
            except SearchUnavailable as exc:
                warning = str(exc)
        ids = {pid for choice in matched.values() for pid, _, _ in matched_products(choice)}
        variants = {key: shortlist(v) for key, v in state.get("features", {}).items()}
        ids.update(pid for pairs in variants.values() for pid, _ in pairs)
        await stage("Уточнение цен", 0)
        offers, rules = await self.catalog.commercial(ids)
        features_by_row = {
            str(row["row_id"]): str(group[0]["row_id"])
            for group in by_query.values()
            for row in group
        }
        assessments = {
            k: {
                o["id"]: o
                for c in state.get("features", {}).get(rep, {}).get("candidates", [])
                for o in c["offers"]
                if o["accepted"]
            }
            for k, rep in features_by_row.items()
        }
        allowed_offers = offers_for_rows(matched, offers, assessments)
        quote_errors = state.setdefault("quote_errors", {})
        if options["refresh"]:
            cutoff = datetime.now(UTC) - timedelta(hours=self.s.spec_quote_ttl_hours)
            checked = set(state.get("checked", []))
            targets = {
                str(o["offer_id"]): o
                for group in allowed_offers.values()
                for o in group
                if o["source_kind"] == "openapi"
                and (
                    not o.get("wholesale_price")
                    or not o.get("quote_seen")
                    or o["quote_seen"] < cutoff
                    or o.get("quote_region") != o.get("region_id")
                )
            }
            for key, offer in targets.items():
                if key in checked:
                    continue
                await stage("Уточнение цен", len(checked))
                error = await self.refresh(job, offer)
                if error:
                    quote_errors[key] = error
                checked.add(key)
                state["checked"] = sorted(checked)
                await persist()
            if targets:
                offers, rules = await self.catalog.commercial(ids)
                allowed_offers = offers_for_rows(matched, offers, assessments)
        await stage("Формирование результата")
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
        summary = dict(
            total=total,
            by_article=0,
            by_name=0,
            priced=0,
            preliminary_priced=0,
            unknown_vat_priced=0,
            warning=warning,
            quotes_checked=len(state.get("checked", [])),
            quote_errors=len(quote_errors),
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
                        if best["id"] in allowed
                    )
                if result:
                    if len(matched[k]) > 4:
                        pid, score = next(
                            (pid, rank)
                            for pid, rank, allowed in matched_products(matched[k])
                            if result["offer_id"] in allowed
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
                if result or all(
                    pid == price["product_id"] for pid, _, _ in matched_products(matched[k])
                ):
                    export_rows.append(price)
            representative = features_by_row.get(k, k)
            extraction = state.get("features", {}).get(representative, {})
            verified = extraction.get("verified", [])
            item["characteristic_extraction"] = {
                "dictionary_version": signature[2],
                "prompt_version": signature[1],
                "status": extraction.get("status")
                or ("error" if k in features_by_row and options["names"] else "not_required"),
                "characteristics": [
                    {field: f[field] for field in ("name", "value", "unit")} for f in verified
                ],
                "evidence": verified,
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
                if extraction["status"] == "error":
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
            if reference is not None:
                references += 1
                reference_total += reference
                if options.get("budget"):
                    summary["priced"] += 1
                    summary["unknown_vat_priced"] += "unknown_vat" in price["estimation_reasons"]
                    export_rows.append(price)
            item["pricing"] = price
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
        await self.jobs.finish(job, summary | {"result_path": str(job["lease_token"])})
