# app/domain/dreno.py
"""Исполнения комплектов DRENO. B4 обозначает модель без типа входного фланца."""

from collections.abc import Mapping

from app.domain.catalog import normalized

_INLETS = {"10011509": "DN65 PN6", "10011514": "DN65 PN10"}
_CATALOG = "https://www.yalla.co.il/yala/uploads/u9698/n/16046558020-1.pdf#page=34"


def inlet(values: Mapping) -> str | None:
    """Вход из таблицы Dreno Pompe B-Type. Выход у обоих DN65 PN6."""
    code = str(values.get("article") or "")
    if code not in _INLETS:
        return None
    expected = {
        "brand": "dreno",
        "series": "coupling set",
        "name": "комплект подключения dreno b4",
        "mpn": "b4",
        "model": "b4",
    }
    if any(normalized(values.get(k)) != v for k, v in expected.items()):
        return None
    if any(values.get(k) for k in ("execution", "variant", "configuration", "size", "kit")):
        return None
    if values.get("_own_dn", "65") != "65" or values.get("_own_pn"):
        return None
    return _INLETS[code]


def supplement(raw: dict) -> dict:
    """Подтверждаем код по исходной строке. В прайсе нет отдельной колонки PN."""
    size = inlet(raw)
    if not size or not raw.get("row") or not raw.get("sheet"):
        return raw
    code = raw["article"]
    cells = raw.get("columns") or {}
    if not isinstance(cells, Mapping) or any(
        normalized(cells.get(k)) != expected
        for k, expected in (("A", "dreno"), ("B", "coupling set"), ("D", code), ("E", "b4"))
    ):
        return raw
    params = raw.get("param") or []
    if not isinstance(params, list) or any(
        not isinstance(p, Mapping)
        or normalized(p.get("name"))
        not in {"бренд", "модель", "серия", "тип изделия", "единица измерения"}
        for p in params
    ):
        return raw
    return dict(
        raw,
        param=[*params, {"name": "Размер входа", "value": size, "unit": None}],
        variant_source={
            "article": code,
            "sheet": raw["sheet"],
            "cell": f"D{raw['row']}",
            "source": _CATALOG,
            "evidence": f"Dreno Pompe, B-Type, стр. 34, вход — {code} B4 {size}",
        },
    )
