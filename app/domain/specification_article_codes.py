# app/domain/specification_article_codes.py
"""Обозначения из C и N. Сначала ищем возможные ключи, затем проверяем их в контексте."""

import re
import unicodedata
from itertools import product

from app.domain.product_identity import CodeIndex, bounded
from app.domain.specification_characteristic_matching import (
    canonical,
    contains,
    organization,
)
from app.domain.xlsx_profile import ZENON_SKU

DASHES = "-‐‑‒–—−"
_TRANSLATION = str.maketrans(dict.fromkeys(DASHES, "-"))
_TOKEN = re.compile(r"[\w]+(?:[-./+][\w]+)*")
_MEASURE = re.compile(
    r"(?:[мm]?\d+(?:[.,]\d+)?(?:[xх×*]\d+(?:[.,]\d+)?){1,3}(?:мм|см|м|mm)?|"
    r"(?:dn|ду|pn|ру|ip|м|m|ral|ст|ø|g|d|l|b|s)\s*[-=]?\s*\d+(?:[.,/]\d+)?|"
    r"\d+(?:[.,]\d+)?(?:мм[²2]?|см|квт|вт|па|мпа|бар|ма|кв|гц|кг|в|а|м|mm|w|v|[pр])|"
    r"(?:гост|gost|дин|din|iso|iec|ту|ост|ен|en)[\s.-]*(?:р\s*)?\d[\d.-]*|"
    r"(?:[фø]|осн\.)?\d+(?:-\d+)?(?:мм|см|час|[ав]|мм2)|"
    r"(?:[фø]|осн\.)\d+(?:-\d+)?|(?:м|m)\d+[-/](?:[мm]?\d+|[0-9][gh]\w*.*)|"
    r"\d+(?:но|нз)(?:\+\d+(?:но|нз))?|\d+/\d+[ав]?|\d+[.,]\d+)"
)
# Не допускаем ни всю размерную цепочку, ни отдельные её фрагменты в индексный запрос.
_NUMBER = r"\d+(?:[.,]\d+)?"
_DIMENSION = re.compile(
    r"(?<![\w./+-])(?:"
    r"(?:гост|gost|дин|din|iso|исо|iec|мэк|ту|ост|ен|en)\s*(?:р\s+)?"
    r"(?:(?:исо|iso|iec|мэк|en|ен)[ /]+)*\d+(?:[.-]\d+)*|"
    rf"[мm]?{_NUMBER}(?:\s*[xх×*]\s*{_NUMBER}){{1,3}}(?:\s*(?:мм|см|м|mm))?|"
    rf"{_NUMBER}\s+(?:мм[²2]?|см|м|кг|вт|гц|квт|мм/с|mm)"
    r")(?![\w/+-]|\.\w)"
)
_STANDARD = re.compile(r"\b(?:гост|gost|дин|din|iso|iec|ту|ост|рал|ral|en)\s*(?:р\s*)?$")
_MARKED = re.compile(r"(?:\bарт(?:икул)?\.?|\bmpn|\bкод изделия)\s*[:№#]?\s*$")


def article(value: str | None) -> str:
    """Сохраняет разделители, исполнение и ведущие нули."""
    return " ".join(
        unicodedata.normalize("NFKC", value or "").lower().translate(_TRANSLATION).split()
    )


def spellings(code: str) -> set[str]:
    """Индекс spec_article уже приводит NFKC, но различает типографские тире."""
    parts = code.split("-")
    if len(parts) == 1:
        return {code}
    dashes = set(unicodedata.normalize("NFKC", DASHES))
    if len(parts) in (3, 4) and " " not in code:
        # Смешанные тире. Ограничиваем число комбинаций на длинных обозначениях.
        return {
            parts[0] + "".join(d + part for d, part in zip(seps, parts[1:], strict=True))
            for seps in product(dashes, repeat=len(parts) - 1)
        }
    return {d.join(parts) for d in dashes}


def valid_code(code: str) -> bool:
    return bool(
        code
        and len(code) <= 240
        and not _MEASURE.fullmatch(code)
        and not _DIMENSION.fullmatch(code)
        and re.search(r"\w", code)
    )


def possible_codes(name: str) -> set[str]:
    """Возможный ключ ещё не факт. Не склеиваем слова через запятую или скобки."""
    s = _DIMENSION.sub(",", article(name))
    tokens = list(_TOKEN.finditer(s))
    result = set()
    for i, first in enumerate(tokens):
        before = s[max(0, first.start() - 32) : first.start()]
        if (
            _STANDARD.search(before)
            or re.match(r",\d", s[first.end() :])
            or re.search(r"\d,$", before)
        ):
            continue
        if re.search(r"\b(?:ду|ру|dn|pn|ip|м|m|ø|ф|осн\.)\s*[:=]?\s*$", before):
            continue
        marked = _MARKED.search(before)
        for last in tokens[i : i + 4]:
            code = s[first.start() : last.end()]
            if len(code) > 240 or not re.fullmatch(r"[\w./+ -]+", code):
                break
            if not valid_code(code) or not bounded(s, first.start(), last.end()):
                continue
            if (
                code.isdecimal()
                and not marked
                and (
                    len(code) < 5
                    or re.match(r'\s*(?:мм|см|м|кг|шт|вт|гц|л|в|а)\b|[×%″"]', s[last.end() :])
                )
            ):
                continue
            if (
                not marked
                and re.fullmatch(r"\d+-\d+|\d{3,4}[kк]", code)
                and not ZENON_SKU.fullmatch(code)
            ):
                continue
            if marked or any(c.isdigit() for c in code):
                result.add(code)
    return result


def source_article(value: object) -> str:
    """Исходник остаётся в документе. Ноль, в том числе числовой, значим."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).strip()
    if article(text) in {
        "-",
        "--",
        "---",
        "н/д",
        "нет артикула",
        "без артикула",
        "не указан",
        "n/a",
    }:
        return ""
    return text


def punctuation_hint(code: str) -> str | None:
    """Только после промаха целого обозначения. Такой результат требует проверки."""
    pairs = {"«": "»", '"': '"', "'": "'", "(": ")", "[": "]", "“": "”", "„": "“"}
    trimmed = code.removesuffix(",").removesuffix(".").strip()
    if len(trimmed) > 2 and pairs.get(trimmed[0]) == trimmed[-1]:
        trimmed = trimmed[1:-1].strip()
    return trimmed if trimmed != code and valid_code(trimmed) else None


def requested_codes(row: dict) -> dict[str, set[str]]:
    direct = article(source_article(row.get("article")))
    return {
        "Article": {direct} if valid_code(direct) else set(),
        "Caption": set() if direct else possible_codes(row["name"]),
    }


def title_key(code: str) -> bool:
    """По имени ищем только компактные обозначения с опорной триграммой."""
    return bool(
        len(code) <= 80
        and _TOKEN.fullmatch(code)
        and re.search(r"[^\W_]{3}", code)
        and any(c.isdigit() for c in code)
        and (len(code) >= 5 if code.isdecimal() else len(code) >= 4)
    )


def mentions(name: str, keys: set[str]) -> set[str]:
    """Длинный составной артикул имеет приоритет над его фрагментами."""
    found = CodeIndex(keys).mentions(article(name))
    return {k for k in found if not any(k != other and f" {k} " in f" {other} " for other in found)}


def caption_code(name: str, code: str) -> str:
    """Возвращает сам фрагмент C с исходным регистром и типом дефиса."""
    for match in re.finditer(
        re.escape(code).replace(r"\-", f"[{DASHES}]").replace(r"\ ", r"\s+"), name, re.I
    ):
        if bounded(name.translate(_TRANSLATION), match.start(), match.end()):
            return match[0]
    return code


def extended_code(code: str, name: str) -> str | None:
    if whole(code, name):
        return None
    text = article(name)
    for match in re.finditer(re.escape(code) + r"[./+-]?\w+(?:[./+-]\w+)*", text):
        if bounded(text, *match.span()):
            return match[0]
    return None


def other_execution(code: str, candidate: str) -> bool:
    """Сходство допустимо только как повод для проверки, не как доказательство MPN."""
    if code == candidate or " " in candidate or not any(c.isdigit() for c in code):
        return False
    if candidate.startswith(code) and _TOKEN.fullmatch(candidate):
        return True
    # Нули остаются значимыми, в том числе в середине составного кода.
    zeros = r"(?<!\d)0+(?=\d)"
    if re.sub(zeros, "", code) == re.sub(zeros, "", candidate):
        return True
    base = re.fullmatch(r"(.+\d\w*[./+-])\w+", code)
    return bool(base and re.fullmatch(re.escape(base[1]) + r"\w+", candidate))


def whole(code: str, title: str) -> bool:
    text = article(title)
    return any(bounded(text, m.start(), m.end()) for m in re.finditer(re.escape(code), text))


def evidence(code: str, card: dict) -> dict:
    """Отличает прямой MPN от артикула одного продавца и кода в заголовке."""
    offers = card.get("offer_facts", [])
    sources = []
    sellers = []
    if article(card.get("mpn")) == code:
        sources.append("products.mpn")
    for offer in offers:
        if article(offer.get("mpn")) == code:
            sources.append("supplier_offers.mpn_raw")
        if offer.get("sku_owner") and article(offer.get("sku")) == code:
            sellers.append(
                dict(
                    supplier_id=offer.get("supplier_id"),
                    offer_id=offer["id"],
                    sku_owner=offer["sku_owner"],
                )
            )
        elif article(offer.get("article")) == code:
            sellers.append(dict(supplier_id=offer.get("supplier_id"), offer_id=offer["id"]))
    # Старые клиенты exact_match передают готовый индекс MPN и краткие карточки.
    if "mpn" not in card and "offer_facts" not in card and not card.get("articles"):
        sources.append("mpn_index")
    if not sources and not card.get("mpn") and not any(o.get("mpn") for o in offers):
        # Марка или серия внутри наименования с отдельным полным кодом исполнения
        # остаётся условием подбора по характеристикам.
        separate = any(
            (other := article(o.get("article"))) and other != code and whole(other, card["name"])
            for o in offers
        )
        named = whole(code, card["name"]) and not separate
        if named and not any(article(o.get("sku")) == code for o in offers):
            if article(card.get("model")) == code:
                sources.append("products.model")
            if card.get("brand") or card.get("manufacturer"):
                sources.append("products.name")
    extended = extended_code(code, card["name"]) if sellers or sources else None
    return dict(code=code, sources=sorted(set(sources)), suppliers=sellers, extended=extended)


def makers(row: dict, features: dict, cards: list[dict], codes: set[str]) -> dict[str, str]:
    """Ищем подтверждённое имя в исходном тексте, не принимая сам код за бренд."""
    result = {}
    if row.get("brand"):
        result["Brand"] = row["brand"]
    text = row["name"]
    for fact in features.get("characteristics", ()):
        if fact.get("source") == "Caption" and fact.get("name") in {
            "Бренд",
            "Производитель",
            "Изготовитель",
        }:
            if contains(canonical(text), canonical(fact["value"])):
                result["Caption"] = fact["value"]
    if explicit := re.search(
        r"\b(?:бренд|производитель|изготовитель)\s*[:=]\s*([a-zа-яё][\w-]*)", text, re.I
    ):
        result["Caption"] = explicit[1]
        return result
    candidates = {
        str(c[k])
        for card in cards
        for c in (card, *card.get("offer_facts", ()))
        for k in ("brand", "manufacturer")
        if c.get(k)
    }
    for value in sorted(candidates, key=lambda v: (-len(v), v)):
        label = organization(value)
        if (
            label
            and label not in codes
            and (
                match := re.search(
                    r"(?<![\w./+-])" + re.escape(label) + r"(?![\w/-]|\.\w)", text, re.I
                )
            )
        ):
            result["Caption"] = match[0]
            break
    if "Caption" not in result:
        for code in sorted(codes):
            prefix, sep, _ = text.partition(caption_code(text, code))
            if sep and (match := re.search(r"\b([A-Z][A-Za-z]{1,23})\s*$", prefix)):
                if match[1].casefold() not in {
                    "mpn",
                    "art",
                    "dn",
                    "pn",
                    "din",
                    "ip",
                    "iso",
                    "led",
                    "pro",
                    "max",
                    "model",
                }:
                    result["Caption"] = match[1]
                    break
    return result
