# app/domain/structured_matching.py
"""Подтверждение требований на конкретном предложении до выбора его цены."""

import re
from collections import defaultdict
from decimal import Decimal

from app.domain import metallservis_matching
from app.domain.catalog_characteristics import effective_values, objects, snapshot_values, triplet
from app.domain.characteristics import dictionary, key
from app.domain.cnp_requirements import pump_conflicts, same_designation, same_flange_pair
from app.domain.energy_request import request as energy_request
from app.domain.kpsr import KV, STAMP, TEMP
from app.domain.kpsr import LIMIT as DRIVE_LIMIT
from app.domain.kpsr_request import core as valve_core
from app.domain.kpsr_request import request as valve_request
from app.domain.specification_characteristic_matching import (
    brand_agrees,
    canonical,
    contains,
    essentials,
)
from app.domain.specification_decisions import details, eligibility, pressure_discrepancy
from app.domain.specification_evidence import cable_designations, comparable, interpreted
from app.domain.specification_profiles import COUNTRIES, assess_profile, clean_row, profile
from app.domain.specification_requirements import (
    IDENTITY,
    comment,
    construction_conflict,
    core_roles,
    offer_evidence,
    source_requirements,
)
from app.domain.specification_technical import assess_technical, requirements, technical_family
from app.domain.valve_requirements import LIMIT
from app.domain.vzlet_ter import COMPACT
from app.domain.vzlet_ter import TYPE as METER


def required_designations(row, wanted, parsed=None):
    """Отмечает исходные обозначения, которые уже будут проверены как структурированные факты."""
    name = row["name"]
    # Составные коды с разделителями проверяются по всем разобранным полям.
    # Не склеиваем последнее «Ду100» с первой буквой исполнения в ложный артикул.
    if any(f["value"] == METER for f in wanted) and (line := COMPACT.search(name)):
        if any(f.get("evidence") == name[line.start() :] for f in wanted):
            name = name[: line.start()]
    residual = essentials(name) | essentials(row.get("note", ""))
    checked = {(fact["name"], comparable(fact)) for fact in wanted}
    if parsed is None:
        parsed = [
            pair
            for field in ("name", "note")
            for pair in interpreted(row.get(field, ""), row["name"])
        ]
    for fact, fragment in parsed:
        if (fact["name"], comparable(fact)) in checked:
            residual.difference_update(essentials(fragment))
    return residual


def facts_by_name(facts):
    result = defaultdict(set)
    for fact in facts:
        result[fact["name"]].add(comparable(fact))
    return result


def matches_value(role, fact, options, requirements):
    """Возвращает совпадение, противоречие либо отсутствие подтверждённой интерпретации."""
    v = comparable(fact)
    if not options:
        return None
    if options == {v}:
        return True
    if role == "type" and v[0] == "кран" and options == {("кран шаровой", "")}:
        return True
    if (
        role == "material"
        and v == ("сталь", "")
        and all(
            re.fullmatch(
                r"(?:(?:оцинкованная|углеродистая|нержавеющая|легированная)\s+)?сталь(?:\s+[\w.]+)?",
                value,
            )
            for value, _ in options
        )
    ):
        return True
    if (
        role == "type"
        and v[0] in {"провод", "кабель"}
        and all(name in requirements for name in ("cable_mark", "cores", "section"))
        and options <= {("провод", ""), ("кабель", "")}
    ):
        return True
    if role == "pitch" and v[0] == "стандартный":
        thread = requirements.get("thread", "")
        expected = (
            dictionary()
            .data["normalization"]["metric_coarse_pitch_mm"]
            .get(thread.removeprefix("м"))
        )
        if expected and options == {(expected, "мм")}:
            return True
    if role == "standard":
        # Список альтернатив даёт основание искать явное подтверждение в названии.
        def norm(s):
            return s.strip().removeprefix("гост ")

        if any(
            "/" in val and norm(v[0]) in {norm(x) for x in val.split("/")} for val, _ in options
        ):
            return None
        if v in options:
            return True
    if role == "cable_mark" and {s for s, _ in options} == {v[0].replace("нг-ls", "нг(а)-ls")}:
        # Отсутствующая категория не подтверждает применимость современного исполнения.
        return None
    return False


def assess(
    row,
    wanted,
    offer,
    primary,
    own,
    shared,
    residual,
    kind,
    material,
    disputed=(),
    *,
    article_match=False,
    source_problem=None,
):
    d = dictionary()
    desc = offer.get("name") or ""
    text = canonical(desc + " " + str(offer.get("mpn") or ""))
    req = {d.definitions[f["name"]].get("role"): comparable(f)[0] for f in wanted}
    # У конфигурируемых изделий название сокращено. Проверяем исходное предложение.
    configured = str(offer.get("configuration_key") or "").startswith("ter-")
    valve = valve_core(kind)
    energy = kind == "энерготехномаш"
    # Название блока не задаёт характеристик исполнения. Параметры варианта
    # публичной таблицы уже разобраны из собственной колонки, вне артикула.
    technical = offer.get("row_name") or desc
    named_facts = (
        [] if configured or valve or energy else [f for f, _ in interpreted(technical, technical)]
    )
    extras, sources, documented = offer_evidence(offer, [*own, *named_facts], req, desc)
    title = facts_by_name(named_facts)
    properties = facts_by_name([*own, *extras, *documented])
    evidence = {}
    requested = {f["name"] for f in wanted} | {f["name"] for f in documented}
    for origin, group in (
        ("supplier_title", named_facts),
        ("supplier", own),
        ("manufacturer", documented),
        ("derived", extras),
    ):
        for fact in group:
            n = fact["name"]
            if n in requested:
                value = " ".join(filter(None, (fact["value"], fact.get("unit"))))
                source = (
                    "supplier_text" if origin == "supplier" and fact.get("evidence") else origin
                )
                values = evidence.setdefault(n, {}).setdefault(source, [])
                if value not in values:
                    values.append(value)
    if "cable_mark" in req:
        for val, _ in properties.get("Тип", set()):
            if re.match(r"^[ак]?ввг", val, re.I):
                mark = next((m for m, _ in cable_designations(val)), val)
                properties[d.roles["cable_mark"]].add((key(mark), ""))
    reference = facts_by_name(primary)
    confirmed = set()
    missing, conflicts = [], []
    unresolved = ["Нет обозначения " + f for f in sorted(residual) if not contains(text, f)]
    if row.get("brand") and not brand_agrees(row["brand"], offer):
        unresolved.append("Не подтверждена организация или торговая марка " + row["brand"])
    # Рабочий предел не является PN. При меньшем пределе исключаем автоматическую
    # замену до проверки рабочего режима даже при совпавшей маркировке поставщика.
    if kind == "кран" and re.fullmatch(r"\d+(?:\.\d+)?", req.get("pn", "")):
        for maximum, measure in properties["Максимальное рабочее давление"]:
            if (
                measure == "бар"
                and re.fullmatch(r"\d+(?:\.\d+)?", maximum)
                and Decimal(maximum) < Decimal(req["pn"])
            ):
                unresolved.append(
                    f"Рабочее давление ограничено {maximum} бар. Для PN{req['pn']} требуется проверка рабочего режима"
                )
    if valve:
        label = next((f["value"] for f in own if f["name"] == STAMP), "")
        if not label.startswith(kind.upper() + " " if kind != "ра" else "РА-"):
            unresolved.append("Не подтверждена маркировка семейства")
        if properties[DRIVE_LIMIT] and any(
            int(v) > int(limit) for v, _ in properties[TEMP] for limit, _ in properties[DRIVE_LIMIT]
        ):
            conflicts.append("Температурное исполнение превышает ограничение привода")
        if not properties[KV] and not any(f["name"] == KV for f in wanted):
            missing.append(dict(name=KV, required_value=None, candidate_value=None))
        if kind == "ра":
            missing.append(
                dict(name="Тип и диапазон регулятора", required_value=None, candidate_value=None)
            )
    if problem := construction_conflict(kind, req, properties, desc):
        conflicts.append(problem)
    if offer.get("cnp_retail"):
        conflicts.extend(pump_conflicts(row, own, evidence))
    issues = {"construction"} if conflicts else set()
    for f in wanted:
        n = f["name"]
        if n in disputed:
            issues.add("disputed")
            conflicts.append(f"Противоречие источников характеристики {n}")
            continue
        role = d.definitions[n].get("role")
        actual = title[n] | properties[n]
        local = matches_value(role, f, properties[n], req)
        named = matches_value(role, f, title[n], req)
        if role == "model" and offer.get("cnp_retail") and same_designation(f, offer, own):
            evidence.setdefault(n, {})["supplier_article"] = [offer["article"]]
            local, named = True, None
        if (
            role == "pn"
            and offer.get("cnp_retail")
            and local is None
            and same_flange_pair(row["name"], technical, title[n], wanted)
        ):
            named = True
        if role == "execution" and offer.get("sheet_profile") == "gazovik":
            # «Фланцевый регулятор» и «фланцевое исполнение» — одна отметка в полосе.
            forms = {("фланцевый", ""), ("фланцевое", "")}
            if comparable(f) in forms and actual and actual <= forms:
                local, named = True, None
        if n in shared and not actual and matches_value(role, f, reference[n], req) is False:
            local = False
            actual = reference[n]
        if (
            valve
            and n == "Климатическое исполнение"
            and f["value"].startswith("У")
            and actual == {("у", "")}
            and f["value"] != "У"
        ):
            local = None
        if (
            valve
            and n == "Тип управления"
            and any(comparable(f)[0] in v.split(" / ") for v, _ in actual)
        ):
            local = True
        if role == "standard":
            required = comparable(f)
            direct = properties[n].copy()
            if not re.search(
                r"\b(?:аналог\w*|или|не по)\s+(?:дин|din|гост|iso)\b|(?:гост|din|iso)\s*[\d.-]+\s*/\s*(?:\d|гост|din|iso)",
                key(desc),
            ):
                direct.update(title[n])
            normative = {v for v in direct if "/" not in v[0] and v[0] not in {"нет", "-"}}
            if required in normative:
                family = required[0].split()[0]
                incompatible = any(v != required and v[0].split()[0] == family for v in normative)
                if required[0] == "гост 11371-78":
                    incompatible |= any(
                        re.fullmatch(r"din (9021|127|6798|6797|7980)", v[0]) for v in normative
                    )
                local, named = (False if incompatible else True), None
            elif not normative or not any(
                v[0].split()[0] == required[0].split()[0] for v in normative
            ):
                local = named = None
        if role == "execution" and kind == "гайка" and not actual:
            # Форма однозначно следует только из прямого стандарта изделия.
            standards = properties[d.roles["standard"]] | title[d.roles["standard"]]
            if standards & {("гост 5927-70", ""), ("гост 5915-70", "")} and not re.search(
                r"\b(?:аналог|или|не по)\b", key(desc)
            ):
                actual = {("шестигранный", "")}
                local = matches_value(role, f, actual, req)
                evidence.setdefault(n, {})["standard"] = ["шестигранный"]
        if role == "accuracy" and not actual:
            standards = properties[d.roles["standard"]] | title[d.roles["standard"]]
            values = {
                key(d.data["normalization"]["standard_accuracy"][v])
                for v, _ in standards
                if v in d.data["normalization"]["standard_accuracy"]
            }
            if values:
                actual = {(v, "") for v in values}
                local = matches_value(role, f, actual, req)
                evidence.setdefault(n, {})["standard"] = sorted(values)
        if role == "type" and material:
            named = (
                any(v in {"эмаль", "краска", "грунтовка"} for v, _ in title[n])
                if title[n]
                else None
            )
        if role == "type" and named is True and local is False:
            # «Биметаллический термометр» уточняет подтверждённый заголовком тип.
            if all(
                v == comparable(f)[0] or v.endswith(" " + comparable(f)[0])
                for v, _ in properties[n]
            ):
                local = True
        if role == "type" and kind == "устройство отборное" and "пито" in key(row["name"]):
            named = any(v == "трубка пито" for v, _ in title[n]) if title[n] else None
        if False in (local, named):
            issues.add(
                "pn_sources"
                if role == "pn" and pressure_discrepancy(comparable(f), actual)
                else role or n
            )
            values = ", ".join(" ".join(filter(None, v)) for v in sorted(actual))
            conflicts.append(
                f"Противоречие: {n} (требуется {f['value']}, у кандидата {values or desc})"
            )
            continue
        if (
            local
            or named
            or (n in shared and matches_value(role, f, reference[n], req) is True)
            or (
                role == "type"
                and not title[n]
                and text.startswith(canonical(f["value"]))
                and contains(text, canonical(f["value"]))
            )
            or (role in {"brand", "maker", "organization"} and brand_agrees(f["value"], offer))
            or (
                role in {"mark", "model", "article", "designation", "series"}
                and contains(text, canonical(f["value"]))
            )
        ):
            confirmed.add(role or n)
        else:
            missing.append(dict(name=n, required_value=f["value"], candidate_value=None))
    if material and not any(f["name"] in {"Цвет", "Цвет RAL"} for f in wanted):
        colors = properties.get("Цвет", set()) | properties.get("Цвет RAL", set())
        missing.append(
            dict(
                name="Цвет материала",
                required_value=None,
                candidate_value=", ".join(v for v, _ in sorted(colors)) or None,
            )
        )
    core = valve_core(kind) or core_roles(kind)
    if energy and any(m["name"] != "Пропускная способность Kvs" for m in missing):
        unresolved.append("Не подтверждена комплектация клапана")
    if any(
        item["name"]
        in {
            LIMIT,
            "Номинальное давление фланцев",
            "Исполнение под привод",
        }
        for item in missing
    ):
        unresolved.append("Не подтверждено заданное исполнение арматуры")
    if valve and not valve <= confirmed:
        unresolved.append("Недостаточно данных для выбора исполнения арматуры")
    if configured:
        if kind != key(METER) or not core or not core <= confirmed:
            unresolved.append("Не подтверждены серия, Ду, давление и материал электродов")
        if missing:
            unresolved.append("Заданная опция комплектации не подтверждена")
        if "Конструктивное примечание" in properties:
            conflicts.append("Не разрешено расхождение параметров поставщика")
        specified = {f["name"] for f in wanted}
        if set(properties) - specified - {"Единица измерения", "Бренд", "Назначение кабеля"}:
            missing.append(
                dict(name="Полная комплектация", required_value=None, candidate_value=None)
            )
    missing_roles = {d.definitions.get(m["name"], {}).get("role") for m in missing}
    sufficient = (
        article_match or energy or bool(core and core <= confirmed and not missing_roles & IDENTITY)
    )
    eligible = eligibility(
        kind, req, confirmed, conflicts, unresolved, issues, missing_roles, source_problem
    )
    status = (
        "conflict"
        if conflicts or (source_problem and source_problem.startswith("Противоречие"))
        else "insufficient"
        if unresolved or source_problem
        else "exact"
        if not missing
        else "preliminary"
        if sufficient
        else "insufficient"
    )
    return dict(
        match_status=status,
        accepted=status in {"exact", "preliminary"},
        **details(wanted, evidence, confirmed, conflicts, source_problem, eligible, status),
        confirmed_roles=sorted(confirmed),
        unconfirmed_characteristics=missing,
        reasons=([source_problem] if source_problem else [])
        + conflicts
        + unresolved
        + ["Не подтверждено: " + m["name"] + " " + str(m["required_value"] or "") for m in missing],
        technical_comment=comment(row, kind, missing, material)
        if status == "preliminary" or material
        else "",
        evidence_sources=sources,
    )


def offer_contexts(card):
    """Изолирует собственные и общие факты для обоих способов подбора."""
    refs = defaultdict(list)
    for src in card["provenance"].get("sources", []):
        refs[src["signature"][0]].append(src)
    meta = card["provenance"]
    text_names = set(meta.get("text_names", ()))
    common = [f for f in card["common"] if f["name"] not in text_names]
    shared = {
        f["name"]
        for f in common
        if "упаков" not in key(f["name"])
        and "фасовк" not in key(f["name"])
        and f["name"] not in {"Единица измерения", "Длина бухты", "Комплектация", "Длина"}
    }
    shared.difference_update(meta.get("current_conflicts", meta.get("conflicts", [])))
    shared.difference_update(meta.get("supplement_names", ()))
    for offer in card["offer_facts"]:
        if card.get("configuration_key"):
            offer = dict(offer, configuration_key=card["configuration_key"])
        primary_group = meta.get("reference_group")
        same_variant = not (
            primary_group
            and offer.get("sku")
            and str(offer.get("supplier_id")) == primary_group[0]
            and str(offer["sku"]) != primary_group[1]
        )
        sources = refs[offer["id"]]
        if sources and (group := sources[0].get("group")):
            sources = [s for s in meta["sources"] if s.get("group") == group]
        own = objects(
            effective_values(
                [
                    (s.get("observed_at", ""), {triplet(f) for f in snapshot_values(common, s)})
                    for s in sources
                ]
            )
        )
        for extraction in meta.get("text_sources", ()):
            if extraction["offer_id"] == str(offer["id"]):
                own.extend(
                    f
                    for f in extraction["facts"]
                    if f.get("usage") != ["search"]
                    and f["name"] not in meta.get("text_conflicts", ())
                )
        yield (
            offer,
            common,
            own,
            shared if meta.get("authoritative") and same_variant else set(),
            meta.get("text_conflicts", ()),
        )


def article_options(row, card, options):
    """Артикул подтверждает основное изделие, но не опции чужого предложения."""
    wanted = [f for f, _ in options]
    results = {}
    for offer, common, own, shared, disputed in offer_contexts(card):
        selection = assess(
            row, wanted, offer, common, own, shared, set(), "", False, disputed, article_match=True
        )
        if selection["accepted"]:
            results[offer["id"]] = selection
    return results


def apply_requested_code(row: dict, offer: dict, assessment: dict) -> None:
    """Совпадение по свойствам без запрошенного кода даёт только ориентир."""
    code = canonical(str(row.get("article") or ""))
    if not code or not assessment["accepted"]:
        return
    if code in {canonical(str(offer.get(k) or "")) for k in ("article", "mpn")} or contains(
        canonical(offer.get("name") or ""), code
    ):
        return
    restriction = re.search(
        r"только данн|замена запрещена|без замен|аналог\w* не допуска",
        canonical(row["name"] + " " + (row.get("note") or "")),
    )
    difference = "Не подтверждён артикул " + code
    assessment.update(
        accepted=False,
        relation="analogue",
        differences=[difference],
        match_status="insufficient",
        pricing_eligibility="excluded" if restriction else "reference_only",
        requires_confirmation=True,
        order_allowed=False,
        reasons=[
            difference,
            *(["Замена запрещена"] if restriction else []),
            *assessment["reasons"],
        ],
    )


def comparison_input(row, verified, parsed=None):
    """Фиксируем требования один раз, включая обозначения, не покрытые словарём."""
    d = dictionary()
    wanted = [
        f
        for f in verified
        if not (
            d.definitions.get(f["name"], {}).get("role") in {"brand", "maker", "organization"}
            and canonical(str(f["value"])) in COUNTRIES
        )
    ]
    specific = any(f["name"] != d.roles["type"] for f in wanted)
    typed = any(f["name"] == d.roles["type"] for f in wanted)
    residual = required_designations(row, wanted, parsed)
    wanted, kind, material, problem = source_requirements(row, wanted)
    if explicit := valve_request(row) or energy_request(row):
        family, wanted = explicit
        kind = key(family)
        typed = specific = True
        residual = set()
    return dict(
        wanted=wanted,
        residual=sorted(residual),
        kind=kind,
        material=material,
        problem=problem,
        sufficient=typed and specific,
    )


def evaluate(row, features, ranked, cards):
    row = clean_row(row)
    custom = features["profile"] if "profile" in features else profile(row)
    technical = features["family"] if "family" in features else technical_family(row)
    required = features.get("requirements") or (requirements(row, technical) if technical else [])
    d = dictionary()
    inputs = features.get("comparison") or comparison_input(row, features.get("verified", []))
    wanted, residual, kind = inputs["wanted"], inputs["residual"], inputs["kind"]
    material, problem = inputs["material"], inputs["problem"]
    diagnostic = []
    accepted = []
    for pid, score in ranked:
        card = cards.get(pid)
        report = {
            "product_id": pid,
            "score": score,
            "source": "postgres" if score is None else "qdrant",
            "offers": [],
        }
        diagnostic.append(report)
        if not card:
            report["reason"] = "Карточка недоступна"
            continue
        report["name"] = card["name"]
        matches = []
        for offer, common, own, shared, disputed in offer_contexts(card):
            assessment = (
                metallservis_matching.assess(
                    row,
                    offer["metallservis"],
                    issue=problem or ("Проверьте расхождения источников" if disputed else None),
                )
                if offer.get("metallservis")
                else assess_technical(row, technical, required, offer, own)
                if technical
                else assess_profile(row, custom, offer, own)
                if custom
                else assess(
                    row,
                    wanted,
                    offer,
                    common,
                    own,
                    shared,
                    residual,
                    kind,
                    material,
                    disputed,
                    source_problem=problem
                    or (None if inputs["sufficient"] else "Недостаточно исходных признаков"),
                )
            )
            if not custom:
                apply_requested_code(row, offer, assessment)
            report["offers"].append(
                {
                    "id": offer["id"],
                    "found_article": offer.get("mpn") or offer.get("article") or card.get("mpn"),
                    "supplier_title": offer.get("name"),
                    **assessment,
                }
            )
            if assessment["accepted"]:
                matches.append(offer["id"])
        if matches:
            core = valve_core(kind) or core_roles(kind)
            identifying = core or {
                "type",
                "execution",
                "dn",
                "pn",
                "length",
                "diameter",
                "thread",
                "model",
                "mark",
                "series",
            }
            signature = (
                ()
                if custom
                else tuple(
                    sorted(
                        (f["name"], comparable(f))
                        for f, _ in interpreted(card["name"], card["name"])
                        if d.definitions[f["name"]].get("role") in identifying
                    )
                )
            )
            roles = {d.definitions[f["name"]].get("role") or f["name"] for f in wanted}
            if not custom and core and core <= roles:
                signature = tuple(sorted((f["name"], comparable(f)) for f in wanted))
            accepted.append((pid, score, matches, signature))
    if not accepted:
        return None, diagnostic
    if any(a[3] != accepted[0][3] for a in accepted):
        for candidate in diagnostic:
            for offer in candidate["offers"]:
                if offer["accepted"]:
                    offer.update(
                        accepted=False,
                        match_status="insufficient",
                        reasons=["Исходные признаки не различают несколько исполнений"],
                        pricing_eligibility="excluded",
                        order_allowed=False,
                        requires_confirmation=True,
                    )
        return None, diagnostic
    accepted.sort(key=lambda a: a[1] if a[1] is not None else -1, reverse=True)
    pid, score, allowed, _ = accepted[0]
    result = [pid, "name", score, allowed]
    if len(accepted) > 1:
        result.append([[other, rank, ids] for other, rank, ids, _ in accepted[1:]])
    return result, diagnostic
