# app/domain/catalog_text.py
"""Однозначные обозначения из исходных названий товаров и проверка цитат модели."""

import re
from functools import lru_cache

from app.domain.characteristics import dictionary, key


def belongs_to_item(row, fact):
    """Отличает само изделие от покрытия, упаковки и перечисленных комплектующих."""
    role = dictionary().definitions.get(fact["name"], {}).get("role")
    if fact["name"] == "Единица измерения" or role == "organization":
        return False
    field = {"brand": "brand", "maker": "manufacturer", "article": "article", "mpn": "mpn"}.get(
        role
    )
    if field:
        value = key(fact["value"])
        if value == key(row.get(field) or "") or value in {
            "no name",
            "noname",
            "без бренда",
            "не указан",
            "неизвестно",
            "н/д",
            "n/a",
            "—",
            "-",
        }:
            return False
    evidence = fact["evidence"]
    title = row["name"]
    if role in {"cores", "section", "cable_mark"}:
        if role == "cable_mark" and key(fact["value"]) in {
            key(row.get(k) or "") for k in ("brand", "manufacturer")
        }:
            return False
        head = re.split(r"[;(]|\s+(?:для|под|без|с|со)\s+", title, maxsplit=1, flags=re.I)[0]
        return bool(
            re.search(r"\b(?:кабел[ьяи]|провод(?:а)?|шнур|патч[- ]корд)\b(?![- ]канал)", head, re.I)
        )
    if role in {"mark", "model", "designation", "series"}:
        primary = re.split(
            r"\s+с(?:о)?\s+(?:электро|пневмо)?приводом\b", title, maxsplit=1, flags=re.I
        )[0]
        if primary != title and evidence in title and evidence not in primary:
            return False
    if role == "type":
        head = re.split(r"[;(\[]|\s+(?:для|под|без|с|со|из)\s+", title, maxsplit=1, flags=re.I)[0]
        pos = head.casefold().find(evidence.casefold())
        # Цитата VLM может содержать всю исходную строку.
        if pos < 0:
            pos = (
                head.casefold().find(fact["value"].casefold())
                if fact["value"].casefold() in evidence.casefold()
                else -1
            )
        return pos >= 0 and len(re.findall(r"[\w-]+", head[:pos])) <= 3
    if role == "thread" and re.match(r"^[мm]\s*\d", key(fact["value"])):
        source = title if evidence in title else row.get("note", "")
        pos = source.find(evidence)
        if pos < 0:
            return False
        prefix = source[:pos]
        if re.search(r"(?:под|для)\s+(?:анод|диск|насадк|аксессуар)\w*\s*$", prefix, re.I):
            return False
        return bool(
            re.search(
                r"резьб|болт|гайк|шпильк|винт|шайб|метчик|плашк|калибр|фитинг|муфт|штуцер|ниппел|футорк|переходник",
                title,
                re.I,
            )
            or re.search(r"резьб\w*\s*[:=]?\s*$", prefix, re.I)
        )
    return True


@lru_cache(maxsize=2)
def patterns(d):
    rules = d.data["normalization"]["catalog_text"]
    labels = [
        (x["name"], re.compile(x["pattern"], re.I), x.get("unit"), x.get("context"))
        for x in rules["labels"]
    ]
    materials = [
        (v, re.compile(r"(?<!\w)(?:" + s + r")(?!\w)", re.I)) for v, s in rules["materials"].items()
    ]
    colors = [
        (v, re.compile(r"(?<!\w)" + s + r"(?:ый|ий|ая|яя|ое|ее|ые|ие|ого|ом|ой)(?!\w)", re.I))
        for v, s in rules["colors"].items()
    ]
    return labels, materials, colors


def literal_facts(name):
    """Не приписывает материал ручки, манжеты или диска всему изделию."""
    d = dictionary()
    labels, materials, colors = patterns(d)

    def fact(label, value, unit, match):
        normalized, issue = d.fact(label, value, unit)
        if not issue:
            return dict(**normalized, evidence=match[0], origin="rule")

    head = re.split(r"[;(]|\s+(?:для|под|без|с|со)\s+", name, maxsplit=1, flags=re.I)[0]
    for label, pattern, unit, context in labels:
        if context and not re.search(context, head, re.I):
            continue
        technical_text = (
            re.split(r"\s+с(?:о)?\s+(?:электро|пневмо)приводом\b", name, maxsplit=1, flags=re.I)[0]
            if label in ("Напряжение", "Мощность")
            else name
        )
        for match in pattern.finditer(technical_text):
            if f := fact(label, next(v for v in match.groups() if v is not None), unit, match):
                yield f
    body = re.split(
        r"\s+(?:для|из\s+комплекта|с(?:о)?\s+(?=\w)|диск\s|манжета\s|рукоятка\s|флажок\s)",
        name,
        maxsplit=1,
        flags=re.I,
    )[0]
    material = []
    for value, pattern in materials:
        match = pattern.search(body)
        if not match:
            match = next(
                (
                    m
                    for m in pattern.finditer(name)
                    if re.search(r",\s*$", name[: m.start()])
                    and re.match(r"\s*(?:,|$)", name[m.end() :])
                ),
                None,
            )
        if match and not any(
            start <= match.start() and end >= match.end() for start, end in material
        ):
            if f := fact("Материал", value, None, match):
                material.append(match.span())
                yield f
    # Цвет основной отделки может следовать за указанием комплектации.
    for value, pattern in colors:
        for match in pattern.finditer(name):
            if re.search(r"[а-яё]/\s*$", name[: match.start()], re.I) or re.match(
                r"\s*/[а-яё]", name[match.end() :], re.I
            ):
                continue
            if match.start() >= len(body) and not re.search(
                r"RAL[- ]?\d{4}\s*\(\s*$", name[: match.start()], re.I
            ):
                continue
            if re.match(r"\s+(?:чугун|ручк|флаж|рукоятк|маховик|рычаг)", name[match.end() :], re.I):
                continue
            if f := fact("Цвет", value, None, match):
                yield f


def literal_proposal(row, proposal, existing):
    """Проверяет тип по началу названия, логический флаг по явной формулировке."""
    n, value, unit, evidence = (proposal[k] for k in ("name", "value", "unit", "evidence"))
    d = dictionary()
    if unit or n not in d.definitions:
        return None
    title = row["name"].strip()
    if n == d.roles["type"] and not any(f["name"] == n for f in existing):
        if (
            re.fullmatch(r"[А-Яа-яЁёA-Za-z]+(?:[ -][А-Яа-яЁёA-Za-z]+){0,2}", value)
            and re.match(re.escape(value) + r"(?!\w)", title, re.I)
            and re.match(re.escape(value) + r"(?!\w)", evidence, re.I)
            and not re.match(r"(?:без|для|под|при|комплектующе[ей])\b", value, re.I)
        ):
            return d.fact(n, value)[0]
    if key(value) not in {"true", "есть", "да"} or not re.search(
        r"(?<!\w)" + re.escape(n) + r"(?!\w)", evidence, re.I
    ):
        return None
    # Одинаковое название свойства под отрицанием не подтверждает его наличие.
    for source in (title, row.get("note") or ""):
        pos = source.find(evidence)
        if pos < 0:
            continue
        start = source.lower().find(n.lower(), pos)
        if start < pos or start >= pos + len(evidence):
            continue
        if re.search(
            r"\b(?:без|нет|не|отсутств\w*)\W+(?:\w+\W+){0,2}$",
            source[max(0, start - 40) : start],
            re.I,
        ):
            continue
        if re.match(r"\s*(?::|—|-)?\s*(?:нет|отсутств\w*)\b", source[start + len(n) :], re.I):
            continue
        return d.fact(n, "да")[0]
    return None
