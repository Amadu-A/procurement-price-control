# app/infrastructure/sources/rosma_groups.py
"""Заголовки прайса РОСМА. Для поиска выбираем подтверждённый тип, для аудита сохраняем дерево."""

import csv
import re
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

from app.application.source_ports import SourcePriceList
from app.infrastructure.sources.rosma_marking import ITEM, MODEL, SERIES

_TECHNICAL = re.compile(r"стандарт\s*\(для прайс[- ]листа\)", re.I)
_GAUGE = re.compile(r"(Т(?:МВ?|В)-\d{3}[РТ]?)(?!\d)", re.I)
_THERMOMETER = re.compile(r"(БТ-\d+\.\d+)(?:-(\d+))?")
_SECTION = re.compile(
    r"(?:манометры|вакуумм?етры|мановакуумм?етры|термоманометры|термометры|датчики|реле)\b",
    re.I,
)


def visible_path(path: list[str]) -> list[str]:
    """Убирает техническую обёртку и повторы, не меняя глубину исходных уровней Excel."""
    result = []
    for label in path:
        if _TECHNICAL.fullmatch(label):
            continue
        if not result or label.casefold() != result[-1].casefold():
            result.append(label)
    return result


def group_conflict(label: str, facts: dict) -> str | None:
    """Сверяет явно заданную группу с маркировкой, не наследуя групповые пределы."""
    model = facts.get(MODEL, "")
    if _GAUGE.match(model):
        gauge = _GAUGE.match(label)
        if gauge and not model.startswith(gauge[1].upper()):
            return f"модель {model}"
        if limit := re.search(r"\bдо\s*(\d+(?:,\d+)?)\s*МПа", label, re.I):
            high = facts.get("Верхний предел измерения давления")
            if high and Decimal(high[0]) > Decimal(limit[1].replace(",", ".")):
                return f"верхний предел {high[0]} МПа"
    if model.startswith("БТ-") and (bt := _THERMOMETER.match(label)):
        if bt[1] != model:
            return f"модель {model}"
        length = facts.get("Длина погружной части")
        if length and bt[2] and bt[2] != length[0]:
            return f"погружная часть {length[0]} мм"
    if model.startswith("ТТ-") and (length := re.search(r"/(\d+)$", model)):
        if limit := re.search(r"\bL\s*до\s*(\d+)\s*мм", label):
            if int(length[1]) > int(limit[1]):
                return f"длина {length[1]} мм"
    return None


def category(path: list[str], facts: dict) -> tuple[list[str], str | None]:
    """Отделяет техническую диагностику исходной группы от пути исполнения."""
    labels = visible_path(path)
    issue = group_conflict(path[-1], facts)
    if issue:
        labels = labels[:-1]
        if series := facts.get(SERIES):
            labels = [
                h
                for h in labels
                if not (m := re.search(r"\bсерии\s*(\d+)", h, re.I)) or m[1] == series
            ]
        if _GAUGE.match(facts[MODEL]):
            prefix = facts[MODEL].split("-")[0]
            labels = [
                h for h in labels if not (m := re.search(r"\b(Т(?:МВ?|В))\b", h)) or m[1] == prefix
            ]
        if facts[MODEL].startswith("БТ-") and labels and "БТ" not in labels[0]:
            labels.insert(0, facts[ITEM])
        labels = labels or [facts[ITEM]]
        labels.append(facts[MODEL])
        issue = f"Приоритет строки ({issue}) над группой «{path[-1]}»"
    return labels or [facts[ITEM]], issue


def _thermometer_title(facts: dict) -> list[str]:
    """Разворачивает слитные обозначения без новой интерпретации единиц и присоединения."""
    parts = [facts[ITEM]]
    if mount := facts.get("Тип присоединения"):
        parts.append(mount.capitalize() + (" присоединение" if mount.endswith("ое") else ""))
    low = facts.get("Нижний предел измерения температуры")
    high = facts.get("Верхний предел измерения температуры")
    if low and high:
        sign = "+" if Decimal(high[0]) > 0 else ""
        parts.append(f"{low[0]}…{sign}{high[0]} °C".replace("-", "−").replace(".", ","))
    if length := facts.get("Длина погружной части"):
        parts.append(f"Длина погружной части {length[0]} {length[1]}")
    return parts


def full_name(path: list[str], facts: dict, marking: str, brand: str, code: str) -> str:
    """Выбирает ближайший заголовок изделия, исключая варианты и пределы целой группы."""
    if marking.startswith("БТ-"):
        parts = _thermometer_title(facts)
    elif marking.startswith("СК-"):
        parts = [facts[ITEM]]
    elif "Исходная маркировка" in facts:
        section = next(
            (
                label
                for label in reversed(path)
                if _SECTION.match(label) and not re.search(r"Па|Pa|В или|до \d", label)
            ),
            facts[ITEM],
        )
        parts = [section]
    else:
        # В названии принадлежности обычно уже есть тип и перечень совместимых приборов.
        parts = [facts[ITEM]] if marking.startswith(("ОС", "УПЗ-", "АГ-М")) else []
    return " · ".join([*parts, marking, f"{brand} {code}"])


def _sample(row: dict) -> str:
    """Фиксирует координату, исходное обозначение, заголовок и путь в карточке."""
    data = row["values"]
    return f"{row['row']} | {row['raw']['marking']} | {data['name']} | " + " / ".join(
        data["category_path"]
    )


def _report_data(doc: SourcePriceList) -> tuple[dict, dict, Counter]:
    """Группирует по физическим номерам заголовков, включая пустые и повторы."""
    headings = {
        issue["row"]: issue for issue in doc.issues if issue["message"] == "Группа без позиций"
    }
    children = defaultdict(list)
    stats = Counter(
        rows=0,
        headers=0,
        lost_groups=0,
        duplicate_headers=0,
        names_without_type=0,
        boundary_errors=0,
        conflicts=0,
        hidden_rows=0,
        priced_headers=0,
    )
    for row in doc.rows:
        raw = row["raw"]
        stats["rows"] += 1
        stats["conflicts"] += int(bool(raw.get("issue")))
        stats["hidden_rows"] += int(raw["hidden"])
        if not any(f["name"] == ITEM and f["value"] for f in raw["param"]):
            stats["names_without_type"] += 1
        path = raw["source_group_path"]
        for level, n in enumerate(raw["source_group_rows"]):
            children[n].append(row)
            if n not in headings:
                headings[n] = dict(
                    label=path[level],
                    level=level,
                    path=path[: level + 1],
                    priced=n in raw["source_group_priced"],
                    hidden=n in raw["source_group_hidden"],
                )
    return headings, children, stats


def write_categories(doc: SourcePriceList, path: Path) -> dict[str, int]:
    """Сверяет границы по соседним заголовкам и выдаёт три среза каждой исходной ветви."""
    headings, children, stats = _report_data(doc)
    # Справа налево находим ближайшего соседа/родителя независимо от состава дочерних строк.
    ends = {}
    next_at = {}
    for n in sorted(headings, reverse=True):
        level = headings[n]["level"]
        ends[n] = min((pos for depth, pos in next_at.items() if depth <= level), default=None)
        next_at[level] = n
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(
            (
                "row",
                "level",
                "source_path",
                "hidden",
                "priced",
                "rows",
                "empty",
                "duplicate_parent",
                "next_boundary",
                "boundary_errors",
                "conflicts",
                "first",
                "middle",
                "last",
            )
        )
        for n in sorted(headings):
            info = headings[n]
            labels = info.get("path", [info["label"]])
            duplicate = len(labels) >= 2 and labels[-1].casefold() == labels[-2].casefold()
            rows = children[n]
            invalid = [r["row"] for r in rows if r["row"] <= n or ends[n] and r["row"] >= ends[n]]
            issues = [f"{r['row']} {r['raw']['issue']}" for r in rows if r["raw"].get("issue")]
            samples = [_sample(rows[i]) for i in (0, len(rows) // 2, -1)] if rows else [""] * 3
            stats["headers"] += 1
            stats["priced_headers"] += int(info["priced"])
            stats["lost_groups"] += int(not rows)
            stats["duplicate_headers"] += int(duplicate)
            stats["boundary_errors"] += len(invalid)
            title = " / ".join(labels)
            writer.writerow(
                (
                    n,
                    info["level"],
                    "'" + title if title.startswith(("=", "+", "-", "@")) else title,
                    info["hidden"],
                    info["priced"],
                    len(rows),
                    int(not rows),
                    int(duplicate),
                    ends[n],
                    ",".join(map(str, invalid)),
                    " | ".join(issues),
                    *samples,
                )
            )
    if stats["headers"] != doc.counts["headers"] or stats["rows"] != doc.counts["product_rows"]:
        raise ValueError("Не все строки прайса РОСМА сверены по группам")
    return dict(stats)
