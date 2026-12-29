# app/domain/specification_evidence.py
"""Проверяемое извлечение характеристик из исходной строки спецификации."""

import re
from functools import lru_cache

from app.domain.catalog_characteristics import triplet
from app.domain.characteristics import dictionary, key
from app.domain.terms import area_for
from app.domain.valve_requirements import FLANGE
from app.domain.valve_requirements import requirements as valve_requirements
from app.domain.vzlet_ter import requirements as meter_requirements

FIELDS = ("name", "article", "brand", "note")
_PN_CONTINUATION = r"[.,]\d|\s*[/×хx–—-]\s*\d+(?!\d|\s*шт\b)"
_PRESSURE = re.compile(
    r"(?<!\w)(?P<dn>(?:Ду|DN)\s*(?P<diameter>\d+))?"
    r"(?P<pn>(?:Ру|PN)\s*[:=]?\s*(?P<value>\d+(?:[.,]\d+)?)\s*(?P<unit>МПа|MPa|бар|bar))"
    rf"(?![\w/]|{_PN_CONTINUATION})",
    re.I,
)
_CABLE_LS = re.compile(
    r"(?<![\w-])(?P<family>[АК]?ВВГ|ППГЭ?|МКШ|ПуГП)[-‐‑–\s]*нг[-‐‑–\s]*(?:\((?P<category>[АAБBВCСДD])\)[-\s]*|(?P<bare>[АA])[-\s]*)?"
    r"(?P<class>FRLSLTx|FRLS|LSLTx|LS|FRHF|HF)(?![\w-])",
    re.I,
)


def cable_designations(text):
    """Читает маркировку из одного наименования, сохраняя класс и явно указанную категорию."""
    for match in _CABLE_LS.finditer(text):
        category = match["category"] or match["bare"]
        if category and category.upper() in {"А", "A"}:
            category = "А"
        family = match["family"].upper()
        mark = (
            ("ПуГП" if family == "ПУГП" else family)
            + "нг"
            + (f"({category.upper()})" if category else "")
        )
        yield mark + "-" + match["class"].upper(), match[0]


@lru_cache(maxsize=4096)
def boundary(fragment):
    return re.compile(r"(?<!\w)" + re.escape(fragment) + r"(?!\w)", re.I)


def designation_parts(value, kind):
    """Читает полностью распознанную запись крепежа по ГОСТ 1759.0 и 18123."""
    if kind == "шайба":
        m = re.fullmatch(r"[АA]\.?(\d+)\.(04)\.(20)", value, re.I)
        if m:
            return [
                ("diameter", m[1], "мм"),
                ("accuracy", "А", None),
                ("execution_number", "1", None),
                ("steel", "Ст." + m[3], None),
                ("coating", "нет", None),
            ]
    if kind == "болт":
        m = re.fullmatch(
            r"[МMмm](\d+)-(\d+[ghe])[хХxX×*](\d+)\.(46|48|56|58|66|68|88|98|109|129)", value
        )
        if m:
            return [
                ("thread", "М" + m[1], None),
                ("fit", m[2].lower(), None),
                ("length", m[3], "мм"),
                ("strength", m[4][:-1] + "." + m[4][-1], None),
            ]
    if kind == "гайка":
        m = re.fullmatch(r"[МMмm](\d+)-(\d+[HНG])\.(\d+)", value)
        if m and m[3] in {
            "4",
            "5",
            "6",
            "8",
            "9",
            "10",
            "12",
            "04",
            "05",
            "21",
            "22",
            "23",
            "24",
            "25",
            "26",
            "31",
            "32",
            "33",
            "34",
        }:
            role = "material_group" if int(m[3]) >= 21 else "strength"
            return [
                ("thread", "М" + m[1], None),
                ("fit", m[2].upper().replace("Н", "H"), None),
                (role, m[3], None),
                ("coating", "нет", None),
            ]
    return []


def interpreted(text: str, context: str):
    return _interpret(dictionary(), text, context, comparison=True)


@lru_cache(maxsize=4096)
def _interpret(d, text: str, context: str, *, comparison: bool):
    """Известные грамматики дают и значение, и конкретное место его происхождения."""
    result = list(valve_requirements(text, context))
    covered_pn = [m.span() for m in FLANGE.finditer(text)] if result else []
    # Правило без единицы может остановиться на «Ру4» внутри «Ру4,0МПа».
    # Полное обозначение нормализуем тем же словарём, что и свойство поставщика.
    for m in _PRESSURE.finditer(text) if comparison else ():
        if any(start <= m.start("pn") < end for start, end in covered_pn):
            continue
        covered_pn.append(m.span("pn"))
        symbol = "МПа" if key(m["unit"]) in {"мпа", "mpa"} else "бар"
        fact, issue = d.fact(d.roles["pn"], m["value"], symbol)
        if not issue:
            result.append((fact, m["pn"]))
        if m["dn"]:
            diameter, issue = d.fact(d.roles["dn"], m["diameter"])
            if not issue:
                result.append((diameter, m["dn"]))
    for parts, fragment in meter_requirements(text, context):
        fact, issue = d.fact(*parts)
        if not issue:
            result.append((fact, fragment))
    for name, forms in d.values.items():
        if d.definitions[name].get("text_via_rule"):
            continue
        candidates = []
        for alias, canonical in forms.items():
            if match := boundary(alias).search(text.replace("ё", "е").replace("Ё", "Е")):
                candidates.append(
                    (match.start(), -len(match[0]), canonical, text[match.start() : match.end()])
                )
        candidates.sort()
        if name == d.roles["type"]:
            candidates = candidates[:1]
        for _, _, value, fragment in candidates:
            result.append((d.fact(name, value)[0], fragment))
    cable_marks = list(cable_designations(text)) if d.contexts["cable"].search(context) else []
    for value, fragment in cable_marks:
        result.append((d.fact(d.roles["cable_mark"], value)[0], fragment))
    if d.contexts["valve"].search(context):
        if purpose := re.search(
            r"\b(?:для\s+(?:установки\s+|подключения\s+)?манометра|под\s+манометр)\b", text, re.I
        ):
            result.append((d.fact(d.roles["purpose"], "для манометра")[0], purpose[0]))
    for name, rule, unit, scope in d.rules:
        if cable_marks and name == d.roles["cable_mark"]:
            continue
        if scope and not d.contexts[scope].search(context):
            continue
        # Сохраняем исходную цитату и её смещения при нормализации тире.
        line = text.replace("—", "-").replace("‐", "-") if name == d.roles["standard"] else text
        for match in rule.finditer(line):
            if name == d.roles["pn"] and (
                any(start <= match.start() < end for start, end in covered_pn)
                or (comparison and re.match(_PN_CONTINUATION, line[match.end() :], re.I))
            ):
                continue
            if name == d.roles["thread"] and (
                text[match.end() :].lstrip().startswith("/")
                or d.unit(key(match[0]))[1] == "volume"
                and re.search(r"\d\s*$", text[: match.start()])
            ):
                # В расходе «15 м3/ч» и объёме «10 м3» единица не обозначает резьбу.
                continue
            if name == d.roles["cable_mark"] and key(match["value"]) == "проводник":
                continue
            fact, error = d.fact(name, match["value"], match.groupdict().get("unit") or unit)
            if not error:
                fragment = (
                    match["value"]
                    if name == d.roles["cable_mark"]
                    else text[match.start() : match.end()]
                )
                result.append((fact, fragment))
    kinds = [key(f["value"]) for f, _ in result if f["name"] == d.roles["type"]]
    for fact, fragment in list(result):
        if fact["name"] == d.roles["designation"] and kinds:
            for role, val, unit in designation_parts(fact["value"], kinds[0]):
                # Пропуск кода 00 означает отсутствие покрытия только в полном
                # обозначении по применимому стандарту, не в одиночном фрагменте.
                if role == "coating":
                    standards = {
                        "шайба": {"ГОСТ 11371-78"},
                        "гайка": {"ГОСТ 5927-70", "ГОСТ 5915-70"},
                    }
                    if not any(
                        f["name"] == d.roles["standard"]
                        and f["value"] in standards.get(kinds[0], ())
                        and re.search(
                            re.escape(fragment) + r"\s+(?:стандартный\s+шаг\s+)?" + re.escape(std),
                            text,
                        )
                        for f, std in result
                    ):
                        continue
                result.append((d.fact(d.roles[role], val, unit)[0], fragment))
    return result


def supported(row, proposal, parsed):
    d = dictionary()
    if not isinstance(proposal, dict) or set(proposal) != {"name", "value", "unit", "evidence"}:
        return None, "Неверная структура характеристики"
    n, v, u, e = (proposal[k] for k in ("name", "value", "unit", "evidence"))
    if (
        not all(isinstance(x, str) and x.strip() for x in (n, v, e))
        or u is not None
        and not isinstance(u, str)
    ):
        return None, "Неверный тип значения"
    link = d.describe(n, u, area_for(row.get("name", "")))
    n = link["name"]
    if not link["definition_id"] or link["resolution"] == "general":
        return None, "Название отсутствует среди канонических"
    inputs = [row.get(k) or "" for k in FIELDS]
    if not any(e in field for field in inputs):
        return None, "Фрагмент отсутствует в исходной строке"
    name, val, symbol, issue = d.normalized(n, v, u or "", link["area"])
    fact = dict(link, name=name, value=val, unit=symbol)
    if issue:
        return None, issue

    def same(left, right):
        return comparable(left) == comparable(right) and left["name"] == right["name"]

    for candidate, fragment in parsed:
        if same(fact, candidate) and fragment in e:
            return fact, None
    role = d.definitions[n].get("role")
    if role == "type" and not u and not any(x["name"] == n for x, _ in parsed):
        head = row["name"].lstrip(" -–—").casefold()
        if (
            key(v) == key(e)
            and re.fullmatch(r"[а-яА-ЯёЁa-zA-Z]+(?: [а-яА-ЯёЁa-zA-Z]+){0,2}", v)
            and boundary(v).match(head)
        ):
            return fact, None
    if (
        role in {"brand", "maker"}
        and legal_name(row.get("brand", ""))
        and not re.search(r"бренд|производитель|изготовитель", e, re.I)
    ):
        return None, "Роль организации не установлена исходным фрагментом"
    if role in {"article", "brand", "maker", "organization"}:
        field = "article" if role == "article" else "brand"
        if row.get(field) and key(v) == key(row[field]) and row[field] in e:
            return fact, None
    if (
        role in {"model", "mark", "designation"}
        and not u
        and re.search(r"[А-Яа-яA-Za-z]", v)
        and re.search(r"\d", v)
    ):
        if boundary(v).search(e) and not any(v in fragment for _, fragment in parsed):
            return fact, None
    for label in [link["original_name"], n, *d.definitions[n]["aliases"]]:
        match = re.search(re.escape(label) + r"\s*[:=]\s*(.+)$", e, re.I)
        if match:
            label, value, unit, err = d.normalized(n, match[1], "", link["area"])
            explicit = dict(name=label, value=value, unit=unit)
            if not err and same(fact, explicit):
                return fact, None
    return None, "Значение или его назначение не подтверждено фрагментом"


def legal_name(value):
    return re.search(r"^\s*(?:ооо|зао|ао|оао|пао)\b", value or "", re.I)


def parsed_fields(row, *, comparison=True):
    d = dictionary()
    parsed = []
    for k in ("name", "note"):
        parsed.extend(_interpret(d, row.get(k) or "", row["name"], comparison=comparison))
    if legal_name(row.get("brand", "")):
        field = row["brand"]
        parsed.append((d.fact(d.roles["organization"], field)[0], field))
    for relation in d.data["normalization"]["brand_relations"]:
        if match := boundary(relation["series"]).search(row["name"]):
            parsed.append((d.fact(d.roles["series"], match[0])[0], match[0]))
    return parsed


def validate_row(row, proposals):
    # В каталоге уточнение единиц и диагностику составных PN выполняет catalog_validation.
    parsed = parsed_fields(row, comparison=False)
    d = dictionary()
    verified = {}
    errors = []
    if not isinstance(proposals, list) or len(proposals) > 80:
        return [], ["Неверный список характеристик"]
    for value in proposals:
        fact, issue = supported(row, value, parsed)
        if issue:
            if not isinstance(value, dict) or "структур" in issue or "тип значения" in issue:
                category = "structure"
            elif "Фрагмент отсутствует" in issue:
                category = "ungrounded"
            elif "Название отсутствует" in issue or "Единица" in issue:
                category = "unsupported_rule"
            else:
                category = (
                    "ungrounded"
                    if any(f["name"] == value.get("name") for f, _ in parsed)
                    else "unsupported_interpretation"
                )
            errors.append({"proposal": value, "reason": issue, "category": category})
        else:
            verified[triplet(fact)] = dict(**fact, evidence=value["evidence"], origin="vlm")
    # Прямо размеченные размеры и типы сохраняются даже при пропуске моделью.
    for fact, evidence in parsed:
        verified.setdefault(triplet(fact), dict(**fact, evidence=evidence, origin="rule"))
    designations = {s for f, s in parsed if f["name"] == d.roles["designation"]}
    for fact, fragment in parsed:
        current = verified[triplet(fact)]
        if fragment in designations and fact["name"] != d.roles["designation"]:
            current.update(origin="designation", evidence=fragment)
            if fact["name"] == d.roles["coating"]:
                current["basis"] = (
                    "Полное обозначение шайбы по ГОСТ 18123"
                    if fragment[0] in "АAаa"
                    else "Код 00 в полном обозначении по ГОСТ 1759.0 опускается"
                )
    return list(verified.values()), errors


def comparable(fact):
    # Старые снимки могут содержать физическую величину в исходной единице или точности.
    d = dictionary()
    if fact["name"] == d.roles["fit"]:
        return fact["value"].strip().replace("Н", "H"), ""
    raw = fact["value"]
    if fact["name"] == d.roles["standard"]:
        raw = raw.replace("—", "-").replace("‐", "-")
    _, value, unit, issue = d.normalized(fact["name"], raw, fact.get("unit") or "")
    return (key(fact["value"]), fact.get("unit") or "") if issue else (key(value), unit or "")
