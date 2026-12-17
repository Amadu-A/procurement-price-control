# app/domain/source_conflicts.py
"""Доказательства тождества и границы публикации одного прайса."""

import re
from collections import Counter
from decimal import Decimal

from app.domain.catalog import normalized

# Отдельный дополнительный идентификатор в конце поля и названия. Не часть модели.
_EXTRA = re.compile(r"(?:^| )([а-яa-z]{2}-[0-9]{10})$")
_PREFIX = re.compile(r"([a-zа-я]{2,8})-([0-9]+-[0-9]+)$")


def limit_exceeded(count: int, total: int, absolute: int, percent: float) -> bool:
    """Ровно на пороге публикация разрешена. Пустую замену каталога не принимаем."""
    permitted = max(int(percent > 0), int(Decimal(total) * Decimal(str(percent)) / 100))
    return count > 0 and (count >= total or count > min(absolute, permitted))


def same_item(old: dict, row: dict, changes: dict) -> str | None:
    """Проверяет только дополнение исходного обозначения при независимых совпадениях."""
    if len(changes) != 1:
        return None
    field, (before, after) = next(iter(changes.items()))
    if field not in {"article", "model"} or not before or not after:
        return None
    values, raw = row["values"], row["raw"]
    prior = old["raw"]
    brand = normalized(values.get("brand"))
    if not brand or brand != normalized(old.get("brand")):
        return None
    title = normalized(values["name"])
    previous = normalized(old["name"])
    if not previous or not title or not before or before == after:
        return None

    # Отдельная серия уже написана в обоих названиях. Изменился лишь префикс артикула.
    prefix = _PREFIX.fullmatch(after)
    if field == "article" and prefix and before == prefix[2]:
        series = prefix[1] + before.split("-")[0]
        if (
            series in previous.split()
            and previous.endswith(" " + before)
            and title == previous[: -len(before)] + after
            and old.get("jde_number")
            and old["jde_number"] == values.get("jde_number")
            and prior.get("info")
            and prior["info"] == raw.get("info")
            and old.get("unit")
            and normalized(old["unit"]) == normalized(values.get("unit"))
            and prior.get("param") == raw.get("param")
        ):
            return "Префикс серии уже указан в названии, совпали второй код, ссылка, единица и исполнение"
        return None

    extra = _EXTRA.search(after)
    if not extra or after not in (extra[1], before + " " + extra[1]):
        return None
    if not all(prior.get(k) and prior[k] == raw.get(k) for k in ("barcode", "offer_id", "param")):
        return None
    if (
        prior.get("_equivalence")
        and normalized(prior.get("model")) == after
        and title == previous
        and before in title.split()
    ):
        return prior["_equivalence"]
    # Перестановка слов допустима только при дословном сохранении полного старого кода.
    if (
        before in previous.split()
        and title.endswith(" " + extra[1])
        and Counter(previous.split()) == Counter(title.split()[:-1])
    ):
        return "Старое обозначение сохранено целиком, совпали штрихкод, ID, название без добавочного кода и все параметры"
    return None
