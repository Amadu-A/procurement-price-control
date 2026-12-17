# app/domain/specification_technical.py
"""Сопоставление назначения и параметров изделия в исходной строке и отдельном предложении."""

import re
from functools import lru_cache
from html import unescape

from app.domain.characteristics import dictionary
from app.domain.specification_measurements import (
    NUMBER,
    OP,
    compare_facts,
    fact,
    measurements,
    normalized,
    numeric,
    operator,
)
from app.domain.terms import area_for

# В первую очередь определяем целое изделие. Упоминание детали не является её заказом.
FAMILIES = {
    "комплект": (r"^комплект\b", "комплект"),
    "плата ввода": (r"(?:плата|панель|пластина) кабельн\w* ввод", "кабельн"),
    "перемычка": (r"перемычк\w* заземл", "перемыч"),
    "рым-болт": (r"\bрым[ -]?болт", "рым-болт|рымболт"),
    "карман": (r"карман.*?(?:документ|схем)", "карман"),
    "клемма с предохранителем": (r"клемм.*?(?:вставк|предохран)", "клемм"),
    "клемма PE": (r"клемм.*?(?:заземл|\bpe\b)", "клемм"),
    "клемма проходная": (r"(?:клемм.*проходн|проходн\w* .*клемм)", "клемм"),
    "вставка": (r"вставк\w* плавк|плавк\w* вставк|предохранитель плавк", "плавк"),
    "переключатель": (r"переключател", "переключател"),
    "вольтметр": (r"вольтметр", "вольтметр"),
    "колодка реле": (r"(?:колодк|розетк).*реле", "реле"),
    "блок-контакт": (
        r"^(?:дополнительн\w+ )?(?:блок[ -]?контакт|контакт\w* (?:блок|дополн))",
        "блок-контакт|дополнител",
    ),
    "УДТ": (
        r"\b(?:узо|удт)\b|выключател\w* дифференциального тока|устройств\w* защитного отключения",
        "узо|дифференциального тока|защитного отключения",
    ),
    "автомат": (r"автоматическ\w* (?:\w+ )?выключател|выключател\w* автоматическ", "автоматич"),
    "контактор": (r"\bконтактор|\bпускател", "контактор|пускател"),
    "реле": (r"реле промежуточн|промежуточн\w* реле", "промежуточн"),
    "аварийный останов": (r"кнопк.*аварийн|аварийн.*кнопк", "кнопк"),
    "кнопка": (r"\bкнопк", "кнопк"),
    "индикатор": (r"(?:ламп|индикатор).*сигнальн|сигнальн.*(?:ламп|индикатор)", "сигнальн"),
    "розетка": (r"\bрозетка", "розетк"),
    "заземление": (r"болт заземл", "болт заземл"),
    "рейка": (r"(?:din|дин)[ -]?рейк|рейк\w* .*?(?:din|дин)", "din-рейк|дин-рейк|рейка din"),
    "короб": (r"короб кабельн|кабель[ -]?канал|перфорированн\w* короб", "перфорирован"),
    "шина": (r"шин\w* медн|медн\w* шин", "шина"),
    "провод": (r"\bпугв", "пугв"),
    "решетка": (r"решетк.*фильтр", "решетк"),
    "вентилятор": (r"\bвентилятор", "вентилятор"),
    "обогрев": (r"(?:на|обо)гревател", "нагревател|обогревател"),
    "термостат": (r"термостат|терморегул", "термостат|терморегул"),
    "питание": (r"(блок|источник) питания", "блок питания|источник питания"),
    "концевик": (r"выключател\w* концев|концев\w* выключател", "концев"),
    "цоколь шкафа": (r"^цоколь\s+(?:для\s+)?шкаф", "цоколь"),
    "шкаф": (r"^шкаф", "шкаф"),
}
FAMILY_PATTERNS = [(k, re.compile(expr)) for k, (expr, _) in FAMILIES.items()]
SAFE_ROLES = {
    "рым-болт": {"резьба", "стандарт"},
    "провод": {"марка", "сечение", "жилы"},
    "автомат": {"полюса", "ток", "кривая"},
    "УДТ": {"полюса", "ток", "утечка", "напряжение"},
    "кнопка": {"цвет", "диаметр", "контакты", "назначение"},
    "вольтметр": {"модель"},
    "индикатор": {"цвет", "диаметр", "напряжение", "технология"},
    "карман": {"формат", "монтаж"},
    "рейка": {"ось 1", "ось 2", "покрытие"},
    "вставка": {"ток", "ось 1", "ось 2"},
    "термостат": {"контакты", "назначение", "температура"},
    "клемма проходная": {"сечение", "зажим"},
    "клемма PE": {"сечение", "цвет"},
    "короб": {"ось 1", "ось 2", "крышка", "исполнение"},
}


def family_of(text):
    name = normalized(text).strip()[:240]
    if re.match(
        r"(?:головка|крышка|держатель|аксессуар|рамка|корпус|катушка|рукоятка|накладка|расцепитель|привод|рукоять|заглушка|кронштейн)\b",
        name,
    ):
        return "аксессуар"
    if re.search(
        r"дифавтомат|дифференциальн\w* автомат|\bавдт\b|дифференциальн\w* тока с|автоматическ\w* выключател\w* дифференциальн",
        name,
    ):
        return "дифавтомат"
    head = re.split(r"\s+(?:для|под|на)\s+", name)[0]
    return next(
        (
            k
            for k, pattern in FAMILY_PATTERNS
            if pattern.search(head) or k in {"карман", "колодка реле"} and pattern.search(name)
        ),
        None,
    )


def technical_family(row):
    name = normalized(row["name"])
    kind = family_of(name)
    if kind not in FAMILIES:
        return None
    if kind in {"вставка", "розетка", "переключатель", "шкаф"} and not re.search(
        r"панельн|нку|нагрузочн|[×хx]\s*\d+\s*мм|выбора фаз|фиксированн", name
    ):
        return None
    return kind


def model_code(name):
    m = re.search(
        r"(?<![\w-])([a-z]{2,8})[ ‑–-]?(\d{3,8}(?:[a-z]+|[-.][a-z\d]+)*)(?![\w-])", name, re.I
    )
    if m and m[1].lower() not in ("din", "gost", "ral", "iec", "ip"):
        return m


def parameters(title, family):
    """Доказательства извлекаются только из переданного фрагмента, до перевода единиц."""
    s = unescape(title)
    output = measurements(s, family)
    output.extend(labelled(s))

    def take(role, pattern, value=None, unit=None):
        if m := re.search(pattern, s, re.I):
            output.append(
                fact(role, m[0], value if value is not None else normalized(m[1]), unit, quote=m[0])
            )

    take("резьба", r"(?<!\w)[мm]\s*(\d+)(?!\d)")
    if family != "рейка":
        take("стандарт", r"\bDIN\s*(\d+)")
    take("формат", r"\b[аa](\d)\b")
    take("полюса", r"(?<!\d)([1-4])\s*(?:[pр]\b|полюс)")
    if m := re.search(r"(≥|>=)?\s*ip\s*(\d{2})", s, re.I):
        output.append(fact("защита", m[0], m[2], op=operator(m[1]), quote=m[0].strip()))
    if family in {"шкаф", "цоколь шкафа"}:
        take("установка", r"\b(напольн\w*|настенн\w*)")
        take("двери", r"\bоднодверн\w*|\b(?:одна|1)\s+дверь\b", "1")
        take("двери", r"\bдвухдверн\w*|\b(?:две|2)\s+двери\b", "2")
        take("цвет RAL", r"\bRAL\s*(\d{4})\b")
        take("климат", r"\b([УХЛТМ]+\d(?:\.\d)?(?:/[УХЛТМ]+\d(?:\.\d)?)*)\b")
        take("ввод кабеля", r"\b(нижний|верхний|боковой)\s+(?:кабельный ввод|ввод кабеля)")
        take("присоединение", r"\b(правого|левого) присоединения")
        take("замок", r"\bдверь с замком\b", "есть")
        take("замок", r"\bдверь без замка\b", "нет")
        take("кабельное окно", r"\b(нижнее|верхнее|боковое)\s+кабельное окно")
    if family == "розетка":
        take("схема", r"[1-4][рp]((?:\+(?:n|pe|e))+)")
    if family in {"индикатор", "автомат", "питание", "контактор", "реле", "вентилятор", "розетка"}:
        for mode in re.finditer(r"(?<![a-z])([ad]c)\b(?!-\d)", s, re.I):
            prefix = normalized(s[: mode.start()]).split(",")[-1]
            role = next(
                (k for k in ("вход", "выход", "катуш", "расцепител") if k in prefix), "рабочий"
            )
            output.append(fact("род тока " + role, mode[0], mode[0].upper()))
    if family == "рейка" and (rail := re.search(rf"\bTH\s*({NUMBER})-({NUMBER})", s, re.I)):
        output.extend(numeric("ось " + str(i), rail[i], "мм", rail[0]) for i in [1, 2])
    if family == "вольтметр" and (m := model_code(s)):
        output.append(fact("модель", m[0], normalized(m[1] + m[2])))
    if family == "автомат":
        a = re.search(
            r"(?<![\w-])([bсcdв])\s*(\d{1,3})(?:\s*[аa])?(?![\w-]|[.,]\d|\s*к[аa])", s, re.I
        )
        b = re.search(r"(?<![\d.,])(\d{1,3})\s*[аa]\s*\(?([bсcdв])\)?(?!\w)", s, re.I)
        if a or b:
            curve, current = a.groups() if a else b.groups()[::-1]
            output.append(
                fact("кривая", (a or b)[0], normalized(curve).translate(str.maketrans("св", "cb")))
            )
            output.append(fact("ток", current, current, "А", quote=(a or b)[0]))
    if family == "провод":
        if m := re.search(r"\b(пугв[а-яa-z]*(?:\s*нг\s*\(?[аa]\)?[ -]*ls)?)", s, re.I):
            output.append(fact("марка", m[0], re.sub(r"[\s()-]", "", normalized(m[0]))))
        cable = re.search(rf"(?<!\d)(\d)\s*[хx×*]\s*({NUMBER})(?![\d.,]\d)", s, re.I)
        if cable:
            output.append(numeric("сечение", cable[2], "мм²", cable[0]))
        if cable or (
            m and normalized(m[1]) == "пугв" and any(v["role"] == "сечение" for v in output)
        ):
            output.append(
                fact("жилы", cable[0] if cable else m[0], cable[1] if cable else "1", "шт")
            )
    if family in {"провод", "клемма PE", "кнопка", "индикатор", "аварийный останов"}:
        if re.search("желт.*зелен|зелен.*желт", normalized(s)) and family in {
            "провод",
            "клемма PE",
        }:
            take("цвет", r"ж[её]лт.*зел[её]н|зел[её]н.*ж[её]лт", "PE")
        else:
            for colour in ("красн", "зелен", "желт", "бел", "син", "черн", "голуб"):
                take("цвет", rf"\b{colour.replace('е', '[её]')}\w*", colour)
    if family in {
        "кнопка",
        "термостат",
        "переключатель",
        "концевик",
        "аварийный останов",
        "блок-контакт",
        "реле",
    }:
        contacts = re.findall(r"(?<!\w)(\d*)\s*(но|нз|no|nc|з|р)(?!\w)", s, re.I)
        if contacts:
            group = "+".join(
                (n or "1") + ("НО" if normalized(v) in ("но", "no", "з") else "НЗ")
                for n, v in contacts
            )
            output.append(fact("контакты", s, group))
        take("положения", r"(\d+)\s*(?:фиксированн\w* )?положен")
    if family == "реле":
        take("контакты", r"(\d+)\s+перекидн")
    for pattern, role, value in [
        ("пуск", "назначение", "пуск"),
        ("стоп", "назначение", "стоп"),
        ("обогрев", "назначение", "обогрев"),
        ("вентиляц", "назначение", "вентиляция"),
        ("пружинн", "зажим", "пружинный"),
        ("винтов", "зажим", "винтовой"),
        (r"\bдверн", "монтаж", "дверной"),
        ("панельн", "монтаж", "панельный"),
        ("с крышк", "крышка", "да"),
        ("без крышк", "крышка", "нет"),
        ("с фиксац", "фиксация", "да"),
        ("без фиксац", "фиксация", "нет"),
        ("перфорир", "исполнение", "перфорация"),
        ("оцинк", "покрытие", "цинк"),
        ("светодиод|\\bled\\b", "технология", "LED"),
        ("неон", "технология", "неон"),
        ("тр[её]хфаз", "фазы", "3"),
        ("однофаз", "фазы", "1"),
        ("независим\\w* расцепител", "расцепитель", "независимый"),
        ("литом корпус", "исполнение", "литой"),
        ("электронн", "управление", "электронное"),
        ("с фильтр", "фильтр", "да"),
        ("с держател", "держатель", "да"),
        ("механическ", "управление", "механическое"),
    ]:
        take(role, pattern, value)
    return output


FIELDS = {
    "количество полюсов": ("полюса", None),
    "тип расцепления": ("кривая", None),
    "номинальный ток": ("ток", "А"),
    "номинальное напряжение": ("напряжение", "В"),
    "отключающая способность": ("отключение", "кА"),
    "диаметр посадки": ("диаметр", "мм"),
    "din": ("стандарт", None),
    "ток утечки": ("утечка", "мА"),
    "сечение жилы": ("сечение", "мм²"),
    "количество жил": ("жилы", "шт"),
    "напряжение катушки": ("напряжение катушки", "В"),
}


@lru_cache(maxsize=2)
def labels(d):
    # FIELDS задаёт допустимые технические роли и их размерности. Написания берём из текущей ревизии.
    names = {
        re.escape(t.spelling).replace(r"\ ", r"\s+")
        for t in d.index.points.values()
        if t.relation != "general" and normalized(t.name) in FIELDS and len(t.spelling) >= 4
    }
    return re.compile(
        r"(?<!\w)("
        + "|".join(sorted(names, key=len, reverse=True))
        + rf")(?:\s*[:=]\s*|\s+)({OP})\s*({NUMBER})(?![\d.,]\d)(?!\s*[-–/×x]\s*\d)",
        re.I,
    )


def labelled(title):
    d = dictionary()
    for m in labels(d).finditer(title):
        term = d.find(m[1], area=area_for(title))
        if not term or term.relation == "general" or normalized(term.name) not in FIELDS:
            continue
        role, unit = FIELDS[normalized(term.name)]
        suffix = ""
        if unit:
            tail = re.match(r"\s*" + re.escape(unit) + r"(?!\w)", title[m.end() :], re.I)
            if not tail:
                continue
            suffix = tail[0]
        elif re.match(r"\w", title[m.end() :]):
            continue
        yield dict(numeric(role, m[3], unit, m[0] + suffix, operator(m[2])), label=m[1])


def supplier_facts(own):
    for item in own:
        target = FIELDS.get(normalized(item["name"]))
        if not target:
            continue
        role, unit = target
        raw = str(item["value"])
        quote = f"{item['name']} {raw} {item.get('unit') or ''}".strip()
        if role == "напряжение" and re.fullmatch(r"\d+\s*\(\d+\)", raw):
            raw = re.sub(r"\s*\((\d+)\)", r"/\1", raw)
        if role == "кривая":
            yield fact(role, raw, normalized(raw).replace("с", "c").replace("в", "b"), quote=quote)
        elif (not unit or unit == item.get("unit")) and re.fullmatch(
            rf"{NUMBER}(?:/{NUMBER})?", raw
        ):
            yield numeric(role, raw, unit, quote)


def requirements(row, family):
    title = row["name"]
    return [fact("тип", title, family), *parameters(title, family)]


def technical_plan(row, family, required):
    """Подсказки влияют лишь на выборку из индекса. Числа проверяются заново при сравнении."""
    hints = []
    code = ""
    for v in required:
        role, val = v["role"], v["value"]
        if role == "тип":
            continue
        if role == "модель":
            code = v["original"]
        if role == "полюса":
            hints.extend([val + "p", val + "р"])
        if role == "сечение":
            hints.extend(["1x" + val, "1х" + val])
        if role == "ток":
            hints.extend([val + "а", val + " а"])
        if role == "кривая":
            amp = next((x["value"] for x in required if x["role"] == "ток"), "")
            hints.extend([val + amp, "(" + val + ")", " " + val + " "])
        hints.extend([v["original"].strip(), val])
    if family == "комплект":
        words = re.findall(r"\b[а-яa-z]{6,}", normalized(row["name"]))[1:4]
        anchors = [x[:7] for x in words] or ["комплект"]
    else:
        anchors = FAMILIES[family][1].split("|")
    return ([code] if code else []), dict(
        profile=True,
        anchors=anchors,
        code=code,
        hints=list(dict.fromkeys(h for h in hints if h))[:14],
        extended=False,
    )


def assess_technical(row, family, required, offer, own):
    title = unescape(offer["name"])
    kind = family_of(title)
    if kind == "УДТ" and any(
        normalized(x["name"]) == "тип расцепления"
        and normalized(x["value"]) in ("b", "c", "d", "с", "в")
        or re.search(r"\bавдт\b", normalized(x["value"]))
        for x in own
    ):
        kind = "дифавтомат"
    got = [fact("тип", title, kind)] if kind else []
    if kind == family:
        got.extend(parameters(title, family))
        if family == "вольтметр":
            for k in ("article", "mpn"):
                if code := model_code(str(offer.get(k) or "")):
                    got.append(fact("модель", code[0], normalized(code[1] + code[2])))
        got.extend(supplier_facts(own))
    checks = compare_facts(required, got)
    confirmed = [x["requirement"] for x in checks if x["result"] in {"equal", "satisfied"}]
    roles = {f["role"] for f in confirmed}
    missing = [
        dict(
            name=x["requirement"]["role"],
            required_value=x["requirement"]["value"],
            candidate_value=None,
        )
        for x in checks
        if x["result"] == "unknown"
    ]
    conflicts = [
        f"{x['requirement']['role']} — нужно {x['requirement']['value']}, указано {x['offered'][0]['value']}"
        for x in checks
        if x["result"] == "conflict"
    ]
    core = SAFE_ROLES.get(family)
    issues = []
    if family in {"комплект", "перемычка", "плата ввода"}:
        issues.append("Не подтверждены состав и комплектность изделия")
    if row.get("brand") and normalized(row["brand"]) not in normalized(
        title + " " + str(offer.get("brand") or "")
    ):
        issues.append("Не подтверждён запрошенный бренд")
    if row.get("article") and normalized(row["article"]) not in {
        normalized(offer.get(k)) for k in ("article", "mpn")
    }:
        issues.append("Не подтверждён артикул")
    if re.search(
        "без замен|только данн|не допуска|по чертеж|по проект|без аналог",
        normalized(row["name"] + " " + (row.get("note") or "")),
    ):
        issues.append("Требуется проверка проектного исполнения")
    if family == "провод" and "цвета" in normalized(row["name"]):
        issues.append("Не определена разбивка длины по цветам")
    if family == "автомат" and re.search(
        "дифференц|узо|расцепител|литом корпус", normalized(title + " " + row["name"])
    ):
        issues.append("Требуется проверка исполнения расцепителя")
    if family == "кнопка" and (
        "гриб" in normalized(title) or re.search("пуск.*стоп", normalized(title))
    ):
        issues.append("Не подтверждено исполнение кнопки")
    if family == "рым-болт" and re.search(
        "поворотн|нержав|кольц\\w* с|лев\\w* резьб", normalized(title + " " + row["name"])
    ):
        issues.append("Требуется проверка исполнения крепежа")
    if family == "вольтметр" and (m := model_code(row["name"])):
        prefix = row["name"][: m.start()].split()
        if prefix and prefix[-1].isupper() and normalized(prefix[-1]) not in normalized(title):
            issues.append("Не подтверждён бренд модели")
    candidate = bool(
        core and core <= roles and "тип" in roles and not (missing or conflicts or issues)
    )
    if not candidate and not issues and not conflicts and not missing:
        issues.append("Недостаточно данных об исполнении для автоматического расчёта")
    reasons = (
        conflicts
        + issues
        + ["Не подтверждено — " + x["name"] + " " + x["required_value"] for x in missing]
    )
    caution = []
    if (
        candidate
        and family == "автомат"
        and "icu" in normalized(row["name"])
        and not any("icu" in normalized(x) for x in [title, *(f["name"] for f in own)])
    ):
        caution.append(
            "Сопоставлена отключающая способность в кА. Обозначение Icu поставщиком не подтверждено"
        )
    status = "conflict" if conflicts else "insufficient"
    return dict(
        accepted=False,
        match_status=status,
        pricing_eligibility="reference_only" if candidate else "excluded",
        relation="analogue",
        differences=issues,
        confirmed_roles=sorted("type" if x == "тип" else x for x in roles),
        confirmed_characteristics=[
            dict(name=f["role"], value=f["value"], unit=f["unit"]) for f in confirmed
        ],
        conflicting_characteristics=conflicts,
        source_conflicts=[],
        unconfirmed_characteristics=missing,
        evidence={f["role"]: {"supplier": [f["evidence"]]} for f in got},
        evidence_sources=["supplier_title"] if confirmed else [],
        checks=checks,
        order_allowed=False,
        requires_confirmation=True,
        reasons=reasons
        or caution
        or ["Сопоставлены указанные признаки. Проверьте исполнение до заказа."],
        technical_comment=". ".join(reasons),
    )
