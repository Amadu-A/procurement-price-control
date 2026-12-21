# app/infrastructure/database/matching_audit/verify.py
"""Заключительная сверка закрытых CSV. Работает на хосте без БД и сторонних зависимостей."""

import csv
import json
import os
import re
import sys
from collections import Counter
from itertools import groupby
from pathlib import Path

_MARK = "## Независимая сверка исходных обозначений"
_NOMINAL = {"Условный проход": r"dn|ду", "Номинальное давление": r"pn|ру"}
_SCOPES = ["same_supplier", "false_merges", "missed_merges"]


def rows(folder: Path, name: str):
    with (folder / (name + ".csv")).open(encoding="utf-8-sig", newline="") as stream:
        yield from csv.DictReader(stream)


def explicit(rows_in_group: list[dict], field: str) -> bool:
    """Ровно одна метка номинала в каждом наименовании, без диапазона, допуска и роли аксессуара."""
    if field not in _NOMINAL:
        return False
    pattern = re.compile(
        rf"(?<!\w)(?:{_NOMINAL[field]})\s*(\d+)(?![\w/×-]|[.,]\d|\s*[-–—/×])", re.I
    )
    values = set()
    for r in rows_in_group:
        title = r["original_name"]
        matches = list(pattern.finditer(title))
        if len(matches) != 1:
            return False
        hit = matches[0]
        if re.search(r"(?:\bдо|\bот|\bдля|\bпод|[<>≥≤])\s*$", title[: hit.start()], re.I):
            return False
        if re.match(r"\s*(?:МПа|кПа|Па)\b", title[hit.end() :], re.I):
            return False
        ev = json.loads(r["evidence"])
        label = str(int(hit[1]))
        numbers = {str(value) for _, _, name, value, _ in ev["values"] if name == field}
        if numbers != {label}:
            return False
        values.add(label)
    return len(values) > 1


def reason(rr: list[dict]) -> str:
    fields = [
        key.removeprefix("conflict:")
        for key in json.loads(rr[0]["flags"])
        if key.startswith("conflict:")
    ]
    for field in fields:
        if explicit(rr, field):
            return "Проверено по обоим названиям — " + field
    if fields == ["Напряжение В"]:
        v = {
            str(value)
            for r in rr
            for _, _, name, value, _ in json.loads(r["evidence"])["values"]
            if name == "Напряжение"
        }
        if v and (v <= {"220", "230", "240"} or v <= {"380", "400", "415"}):
            return "Уточнить диапазон питающей сети"
    return "Проверить единицы и исполнение — " + ", ".join(fields)


def verify(folder: Path, sha: str):
    csv.field_size_limit(32 * 1024 * 1024)
    summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    counters = {name: Counter() for name in _SCOPES}
    records = {}
    checked = []
    for r in rows(folder, "groups"):
        name = r["scope"]
        counters[name][r["verdict"]] += 1
        if name == "missed_merges" and r["decision"] == "match":
            checked.append(r)
        elif name != "missed_merges" and r["verdict"] in {"conflict", "mixed"}:
            records[r["group"]] = r
    causes = Counter()
    examples = []
    for name in _SCOPES:
        baseline = summary["scopes"][name]
        if counters[name] != baseline["verdicts"]:
            raise ValueError("Разные итоги индекса и сводки")
        count = 0
        for key, group in groupby(rows(folder, name), key=lambda r: r["group"]):
            batch = list(group)
            count += len(batch)
            if key not in records:
                continue
            entry = records[key]
            label = reason(batch)
            causes[label] += 1
            if label.startswith("Проверено"):
                examples.append((key, label, entry["decision"], entry["explanation"], batch))
        if count != baseline["rows"]:
            raise ValueError("Неполный файл " + name)
    if sum(causes.values()) != len(records):
        raise ValueError("Не все сигналы сверены")
    with (folder / "replay_matches.csv").open("w", encoding="utf-8-sig", newline="") as out:
        writer = csv.DictWriter(
            out,
            fieldnames=[
                "group",
                "products",
                "suppliers",
                "selection",
                "verdict",
                "reason",
                "explanation",
            ],
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(checked)
    joint = sum(r["decision"] == "match" for r in records.values())
    extra = dict(
        sha=sha,
        explicit=len(examples),
        signals=len(records),
        causes=causes,
        replay_matches=len(checked),
        joined_signals=joint,
        explicit_joined=sum(t[2] == "match" for t in examples),
    )
    summary["verification"] = extra
    text = (folder / "REPORT.md").read_text(encoding="utf-8").split(_MARK)[0].rstrip()
    text += f"""

{_MARK}

Сверка файлов на сервере выполнена кодом `{sha}`. Количество участников и распределения
трёх выборок совпали со сводкой. Для {len(records)} сигналов на общих карточках и внутри
одного поставщика проверены исходные обозначения. В {len(examples)} группах в каждом
наименовании явно указан один и тот же вид номинального параметра DN или PN,
но различаются его значения. Значение проверено также по извлечённому полю каждой строки.
Такие предложения нельзя безусловно считать взаимозаменяемыми. Это подтверждает
противоречие исходных данных. Ошибку входного прайса и ошибку назначения UUID
окончательно различит проверка заводского обозначения.

В изолированном повторе текущий алгоритм оставляет вместе {joint} из {len(records)} спорных групп,
из них с прямым противоречием номиналов — {extra["explicit_joined"]}. Для остальных сигналов
проверять роль и единицы поля. В частности, указание разных напряжений одной сети
само по себе не доказывает разные модели.

"""
    for label, n in sorted(causes.items()):
        text += f"- {label} — {n} групп.\n"
    text += f"""
### Раздельные карточки, которые воспроизведение собирает вместе

В `replay_matches.csv` приведены {len(checked)} групп, в которых планировщик в изоляции
получил одну карточку. Строки связаны по group с `missed_merges.csv`. Если итог
insufficient, полного доказательства общего изделия нет. Проверять отдельно попадание
в SQL-выборку при первичной загрузке, сохранение прежних ID при обновлении и
ограничения скидок и 1С. Историческая причина не выводится из одного повтора.

### Прямые противоречия и восстановленное решение
"""
    for key, label, decision, explanation, batch in examples:
        text += f"\n**{key}**. {label}. Прогон `{decision}`. {explanation}\n\n"
        for r in batch:
            title = " ".join(r["original_name"].split()).replace("<", "&lt;").replace(">", "&gt;")
            text += f"- {r['supplier']} · {r['source']} · {r['sheet_name']} · {r['row_number']} — {title}\n"
    (folder / "REPORT.md").write_text(text, encoding="utf-8")
    (folder / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return extra


if __name__ == "__main__":
    os.umask(0o077)
    print(verify(Path(sys.argv[1]), sys.argv[2]))
