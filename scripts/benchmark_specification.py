# scripts/benchmark_specification.py
"""Ограниченный замер размеров пакета на одной выборке, с независимыми контрольными признаками."""

import argparse
import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

from app.application.specification_name_matching import check_response, validate_features
from app.domain.specification_characteristic_matching import canonical
from app.domain.structured_matching import evaluate
from app.infrastructure.specification_io import inspect_file, rows, write_json
from app.infrastructure.specification_search import SearchUnavailable, SharedModels

# Размеченные обозначения из контрольной спецификации. Названия используются исключительно из файла.
GOLD = (
    "ТС-201-2-2-1-1-Е2|двухканальный",
    "ПП-200|1,280-320,0",
    "КТПТР-05/Г36.3",
    "4...20мА|МТ100М",
    "АПД-03",
    "фланцевая|Ду200",
    "горячей воды|Ду50",
    "Ду50|Qn=15|Qmax=30|муфтовый",
    "Ду15|бобышка",
    "трубка Пито|Ду15",
    "латунный|3-х ходовой|Ду15|Ру25",
    "КВВГнгLS|3х1,5",
    "КММ|2х0,35",
    "КММ|4х0,35",
    "РЗЦХ-12",
    "стальной|плоский|Ду200|Ру25|Ст.20",
    "паронитовая|Ду200|Ру40",
    "М20х80|ГОСТ 7798-70",
    "ф20мм|ГОСТ 11371-78",
    "М20|ГОСТ 5927-70",
    "2 слоя|КО-8104",
    "цветографическая маркировка",
    "ВВГнгLS|3х1,5",
    "КММ|2х0,35",
    "КММ|2х0,35",
    "КММ|4х0,35",
    "КММ|2х0,35",
    "КММ|2х0,35",
    "КММ|2х0,35",
    "КММ|4х0,35",
    "КММ|2х0,35",
    "КММ|2х0,35",
)
FAMILIES = (
    ("Кабель", "КММ", "4х0,35", "2х0,35"),
    ("Труба", "полипропиленовая", "20 мм", "200 мм"),
    ("Фланец", "плоский", "Ду200 Ру25", "Ду200 Ру16"),
    ("Болт", "оцинкованный", "М20х80", "М20х60"),
    ("Насос", "циркуляционный", "230 В", "380 В"),
    ("Выключатель", "автоматический", "16 А", "32 А"),
    ("Комплект", "монтажный", "DN50", "DN80"),
)


def sample(path):
    doc, _ = inspect_file(path, path.name, 200, 16_000_000)
    real = rows(doc, 200)
    if len(real) != len(GOLD):
        raise ValueError("Ожидается контрольная спецификация из 32 строк")
    cases = [(r, g.split("|"), None) for r, g in zip(real, GOLD, strict=True)]
    for i in range(168):
        kind, mark, size, other = FAMILIES[i % len(FAMILIES)]
        series = f"КС-{i // len(FAMILIES) + 10}"
        name = f"{kind} {mark} {size} серия {series}"
        cases.append(
            (
                dict(row_id=len(cases), name=name, unit="шт.", brand="", note=""),
                [mark, size, series],
                name.replace(size, other),
            )
        )
    return cases


async def run(args):
    client = SharedModels(
        SimpleNamespace(
            spec_vlm_url=args.url,
            spec_vlm_model="shared-vlm",
            spec_model_timeout=args.timeout,
            spec_vlm_tokens=24576,
        )
    )
    cases = sample(args.input)
    report = {}
    if args.compare_prompts:
        actual = [cases[i][0] for i in (3, 14, 15, 16, 17, 23, 25)]
        for mode in ("selected", "compact", "full"):
            started = time.monotonic()
            result = await client.extract(actual, mode)
            try:
                content = json.loads(result["content"]) if result["finish"] == "stop" else None
            except ValueError:
                content = None
            report[mode] = {
                "rows": actual,
                "requests": 1,
                "retries": 0,
                "seconds": round(time.monotonic() - started, 3),
                **result,
                "validation": check_response(content, actual),
            }
            write_json(args.output, report)
        return
    for size in (10, 25, 50, 100, 200):
        stats = dict(
            requests=0,
            accepted_rows=0,
            json_valid=0,
            truncated=0,
            prompt_tokens=0,
            completion_tokens=0,
            omitted=0,
            invented=0,
            false_matches=0,
            negative_pairs=0,
            positive_matches=0,
        )
        started = time.monotonic()
        for start in range(0, len(cases), size):
            part = cases[start : start + size]
            actual = [r for r, _, _ in part]
            stats["requests"] += 1
            try:
                result = await client.extract(actual)
            except SearchUnavailable as error:
                stats["error"] = str(error)
                report[str(size)] = stats
                write_json(args.output, report)
                return
            for key in ("prompt_tokens", "completion_tokens"):
                stats[key] += result["usage"].get(key, 0)
            stats["truncated"] += result["finish"] == "length"
            try:
                content = json.loads(result["content"])
                stats["json_valid"] += 1
            except ValueError:
                content = {}
            valid = validate_features(content, actual) if result["finish"] == "stop" else {}
            stats["accepted_rows"] += len(valid)
            checked = check_response(content, actual)
            stats["invented"] += sum(len(v["errors"]) for v in checked.values())
            for row, gold, negative in part:
                features = valid.get(row["row_id"], {})
                collected = canonical(
                    " ".join(
                        f["evidence"] for f in features.get("verified", []) if f["origin"] == "vlm"
                    )
                )
                stats["omitted"] += sum(canonical(x) not in collected for x in gold)
                if negative:
                    stats["negative_pairs"] += 1
                    for key, name in (
                        ("positive_matches", row["name"]),
                        ("false_matches", negative),
                    ):
                        card = {
                            "name": name,
                            "common": [],
                            "provenance": {},
                            "offer_facts": [{"id": "offer", "name": name, "brand": row["brand"]}],
                        }
                        found, _ = evaluate(row, features, [("x", 1.0)], {"x": card})
                        stats[key] += bool(found)
            stats["seconds"] = round(time.monotonic() - started, 2)
            stats["rows_per_second"] = round((start + len(part)) / stats["seconds"], 2)
            report[str(size)] = stats
            write_json(args.output, report)
        print(size, stats, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--url", default="http://shared-vlm:8000/v1")
    parser.add_argument(
        "--compare-prompts",
        action="store_true",
        help="Сравнить три варианта словаря на семи реальных позициях",
    )
    parser.add_argument("--timeout", type=int, default=300)
    asyncio.run(run(parser.parse_args()))
