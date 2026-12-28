# app/domain/ld_fittings.py
"""Сопоставление полного обозначения LD без потери суффиксов и исполнения."""

import re
from collections.abc import Mapping
from html import unescape

_CODE = re.compile(r"(?<![\w./+-])ld\.\d+(?:\.[\w×-]+)+", re.I)
_ALIASES = {"ld", "ld pride", "лд прайд", "лд", "ld прайд"}
_DN = re.compile(r"(?:\bdn|\bду)\s*(\d+(?:\s*[xх×]\s*\d+)*)", re.I)
_VALVE = re.compile(r"^(?:кран\s+шаровой|шаровой\s+кран)\b", re.I)
_PRIDE = re.compile(r"\bpride\b", re.I)
_GAS = re.compile(r"\bгаз\s+pride\b", re.I)
_SHORT = re.compile(r"\bLD\s+47\.\d{2}\.[ВН]-[ВН]\.[РБ]\s*$", re.I)
_TAG = re.compile(r"\bLD\s+47\.1[12]2\.2\.(?:32|40|50)\.M02(?:\s+(GAS))?\s*$", re.I)
_OTHER = re.compile(r"\b(?:аналог|взамен|вместо|совместим\w*|для|под|кроме|не)\b", re.I)
_TYPES = {
    "угольник": "угол",
    "угол": "угол",
    "заглушка": "заглушка",
    "пробка": "пробка",
    "контргайка": "контргайка",
    "уголок": "угол",
    "муфта": "муфта",
    "ниппель": "ниппель",
    "переход": "переход",
    "тройник": "тройник",
    "футорка": "футорка",
    "штуцер": "штуцер",
}


def valve_medium(row: Mapping) -> tuple[str, str] | None:
    """Исполнение крана LD Pride и собственная цитата. Короткий индекс общий для двух сред."""
    title = row.get("name") or ""
    if "47." not in title or (row.get("brand") or "").casefold() not in _ALIASES:
        return None
    if not _VALVE.match(title) or not _PRIDE.search(title):
        return None
    # В прайсе после исполнения самого крана стоит ссылка на аналог 11б27п1.
    gas = _GAS.search(title)
    if gas and _SHORT.search(title) and not _OTHER.search(title[: gas.start()]):
        return "да", gas[0]
    # В заводской серии с биркой самостоятельные артикулы заканчиваются на
    # M02 (жидкость) и M02 GAS (газ). Не достраиваем сокращённые коды.
    tag = _TAG.search(title)
    if not tag or _OTHER.search(title) or re.search(r"\bLD\s+47\.", title[: tag.start()], re.I):
        return None
    if tag[1]:
        return "да", tag[0].strip()
    if not re.search(r"\b(?:газ\w*|gas)\b", title, re.I):
        return "нет", tag[0].strip()
    return None


def ld_code(value: str) -> str:
    """Уравнивает разделители только между цифрами внутри полного заводского артикула."""
    return _CODE.sub(lambda m: re.sub(r"(?<=\d)[хХ×](?=\d)", "x", m[0]), value)


def ld_source_key(value: str) -> str | None:
    """Полный ключ серии для индексного поиска при любом написании разделителей размеров."""
    if _CODE.fullmatch(value):
        return re.sub(r"(?<=\d)[XХ×](?=\d)", "x", value.upper())
    return None


def ld_marking(facts: Mapping) -> tuple[str, str] | None:
    if facts.get("brand", "").casefold() not in _ALIASES:
        return None
    explicit = {v for k in ("mpn", "article") if _CODE.fullmatch(v := facts.get(k, ""))}
    title = facts.get("name", "")
    mentions = set()
    for match in _CODE.finditer(title):
        if re.search(
            r"(?:аналог|вместо|для|совместим с)\s+(?:ld\s+)?$", title[: match.start()], re.I
        ):
            continue
        mentions.add(match[0])
    codes = {ld_code(c).lower() for c in explicit | mentions}
    return ("ld", codes.pop()) if len(codes) == 1 else None


def normalize_ld(facts: dict[str, str]) -> None:
    if not any(_CODE.search(facts.get(k, "")) for k in ("mpn", "article", "name")):
        return
    for k in ("mpn", "article", "model", "name"):
        if k in facts:
            facts[k] = ld_code(unescape(facts[k]) if k == "name" else facts[k])
    if facts.get("brand") in _ALIASES:
        facts["brand"] = "ld"


def fitting_conflict(left: Mapping, right: Mapping) -> bool:
    """Отсекает прямые противоречия описаний даже при совпадающем коде."""
    names = [unescape(f.get("name", "")).lower() for f in (left, right)]
    types = [_TYPES.get(n.split()[0]) if n.split() else None for n in names]
    diameters = []
    threads = []
    material = []
    for name in names:
        dn = _DN.search(name)
        diameters.append(tuple(re.split(r"\s*[xх×]\s*", dn[1])) if dn else ())
        words = re.findall(r"(?<![а-я])(?:вр|нр|нар|вн)(?![а-я])", name)
        threads.append([{"нар": "нр", "вн": "вр"}.get(word, word) for word in words])
        material.append(
            next(
                (term for term in ("латун", "полипропилен", "нержавеющ", "чугун") if term in name),
                None,
            )
        )
    if all(types) and types[0] != types[1]:
        # Наружную пробку дистрибьюторы также называют заглушкой с наружной резьбой.
        if set(types) != {"пробка", "заглушка"} or threads != [["нр"], ["нр"]]:
            return True
    if all(threads) and (
        set(threads[0]).isdisjoint(threads[1])
        or (len(threads[0]) == len(threads[1]) and threads[0] != threads[1])
    ):
        return True
    return bool(
        (all(diameters) and diameters[0] != diameters[1])
        or (all(material) and material[0] != material[1])
        or any("без упаковки" in x and "в упаковке" in y for x, y in (names, names[::-1]))
        or any("без покрытия" in x and "никел" in y for x, y in (names, names[::-1]))
    )
