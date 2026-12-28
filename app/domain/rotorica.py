# app/domain/rotorica.py
"""Собственные обозначения двух инструментов Rotorica из противоречивой поставки."""

import re
from collections.abc import Mapping

from app.domain.catalog import normalized

_PRESS = "RT.1412054"
_DRILL = "RT.91180204"
_PRESS_MODEL = "ProPresser M54E"
_DRILL_MODEL = "Impact Drill 80B"
_DRILL_TITLE = re.compile(
    r"шурупов[её]рт аккумуляторный ударный rotorica impact drill 80b, 80 нм, 20 в, "
    r"2 аккумулятора 4 ач \(makita\), зу, в кейсе bmc rt\.91180204"
)


def xml_correction(xml: Mapping) -> str | None:
    """ВИ 28.12.2026. По этому SKU /v1/products подтвердил полный код из названия.

    Ограничиваем уточнение проверенной редакцией комплекта. При смене изделия,
    состава или обозначения прежнее решение к новому наблюдению неприменимо.
    """
    if (
        xml.get("sku") == "31146888"
        and normalized(xml.get("vendor")) == "rotorica"
        and normalized(xml.get("vendorCode")) == _PRESS.casefold()
        and normalized(xml.get("model")) == _PRESS_MODEL.casefold()
        and _DRILL_TITLE.fullmatch(normalized(xml.get("name")))
    ):
        return _DRILL
    return None


def tool_model(values: Mapping) -> str | None:
    """Артикул и полное название должны независимо указывать на один инструмент."""
    if normalized(values.get("brand")) != "rotorica":
        return None
    code = normalized(values.get("article"))
    if values.get("mpn") and normalized(values["mpn"]) != code:
        return None
    name = normalized(values.get("name"))
    model = normalized(values.get("model"))
    if (
        code == _PRESS.casefold()
        and name == "пресс электрогидравлический дн 12-110мм propresser m54e rotorica rt.1412054"
        and model in ("", _PRESS_MODEL.casefold())
    ):
        return _PRESS_MODEL
    if (
        code == _DRILL.casefold()
        and _DRILL_TITLE.fullmatch(name)
        and model in ("", _DRILL_MODEL.casefold(), _PRESS_MODEL.casefold())
    ):
        return _DRILL_MODEL
    return None
