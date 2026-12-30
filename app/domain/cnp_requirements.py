# app/domain/cnp_requirements.py
"""Собственные параметры насоса CNP при проверке заявки по артикулу и названию."""

import re
from decimal import Decimal

from app.domain.cnp_identity import code

_NUMBER = r"\d+(?:[.,]\d+)?"
_POWER = re.compile(rf"(?<![\w.,])({_NUMBER})\s*кВт\b", re.I)
_QUALIFIED = re.compile(
    r"(?:[<>≤≥≈×х*/–—…-]|\b(?:до|от|около|минимум|максимум|более|менее|серии|двигателя))\s*$",
    re.I,
)
_TEMP = re.compile(rf"\bдо\s*([+−-]?{_NUMBER})\s*°\s*[CС]\b", re.I)
_SPAN = re.compile(rf"([+−-]?{_NUMBER})…([+−-]?{_NUMBER})")
_FLANGE = re.compile(r"(?<!\w)PN\s*(\d+)\s*/\s*PN\s*(\d+)(?![\w./])", re.I)


def _number(value: str) -> Decimal:
    return Decimal(value.replace(",", ".").replace("−", "-"))


def same_designation(fact: dict, offer: dict, own: list[dict]) -> bool:
    """VLM может отнести к модели полный артикул колонки исполнения."""
    value = code(fact["value"])
    return bool(
        value
        and value == code(offer.get("article"))
        and {code(f["value"]) for f in own if f["name"] == "Артикул"} == {value}
    )


def same_flange_pair(caption: str, title: str, values: set, wanted: list[dict]) -> bool:
    """Двойная маркировка присоединения должна совпасть полностью и в том же порядке."""
    pairs = _FLANGE.findall(caption)
    if len(pairs) != 1 or pairs != _FLANGE.findall(title):
        return False
    requested = [f["value"] for f in wanted if f["name"] == "Номинальное давление"]
    return (
        tuple(requested) == pairs[0]
        and len(values) == 2
        and {v for v, _ in values} == set(requested)
    )


def pump_conflicts(row: dict, own: list[dict], evidence: dict) -> list[str]:
    """Только однозначные запросы и параметры строки. Пределы серии сюда не попадают."""
    caption = row["name"]
    if not re.search(r"\bнасос\b", caption, re.I):
        return []
    issues = []
    powers = {
        f["value"]
        for f in own
        if f["name"] == "Мощность" and f.get("unit") == "кВт" and re.fullmatch(_NUMBER, f["value"])
    }
    wanted = list(_POWER.finditer(caption))
    if len(powers) == len(wanted) == 1 and not _QUALIFIED.search(caption[: wanted[0].start()]):
        actual = next(iter(powers))
        value = wanted[0][1]
        evidence.setdefault("Мощность", {})["supplier"] = [f"{actual} кВт"]
        if _number(actual) != _number(value):
            issues.append(f"Мощность насоса — требуется {value} кВт, в строке CNP {actual} кВт")
    ranges = {
        f["value"]
        for f in own
        if f["name"] == "Температура рабочей среды" and f.get("unit") == "°C"
    }
    temperatures = _TEMP.findall(caption)
    if len(ranges) == len(temperatures) == 1 and not re.search(
        r"окружающ|воздух|хранени|транспортиров", caption, re.I
    ):
        span = next(iter(ranges))
        if bounds := _SPAN.fullmatch(span):
            value = temperatures[0]
            evidence.setdefault("Температура рабочей среды", {})["supplier"] = [f"{span} °C"]
            if not _number(bounds[1]) <= _number(value) <= _number(bounds[2]):
                issues.append(f"Требуется до {value} °C, рабочая среда CNP {span} °C")
    return issues
