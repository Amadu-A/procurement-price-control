# scripts/replay_petrovich_moscow.py
"""Сверка исторического журнала с цепочкой обработки списков. Сеть и запись в БД исключены."""

import argparse
import asyncio
import hashlib
import json
import re
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from app.infrastructure.sources import petrovich as p
from app.infrastructure.sources.petrovich_host import CONTROL


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _records(section, page):
    """Заполняем только подтверждённые поля. Для остальных сохраняем пропуск."""
    examples = {entry["code"]: entry for entry in section["examples"]}
    records = []
    for row in section["audit"]:
        if row["page"] != page["no"]:
            continue
        code = row["code"]
        _require(
            re.fullmatch(r"[0-9]+", code) and row["href_checked"],
            "Нет подтверждённого кода или ссылки",
        )
        _require(row["region"] == "Москва" and row["name"] and row["unit"], "Неполная строка")
        example = examples.get(code)
        if example:
            _require(
                urlsplit(example["url"]).path == f"/product/{code}/"
                and len(example["param"]) == row["spec_count"]
                and all(example[k] == row[k] for k in ("name", "unit", "retail", "page")),
                "Пример расходится с журналом",
            )
        records.append(
            dict(
                code=code,
                name=row["name"],
                url=p.MOSCOW + f"product/{code}/",
                param=example["param"] if example else [],
                unit=row["unit"],
                unit_label=example["unit_label"] if example else None,
                price_quantity=row["qty"],
                retail=row["retail"],
            )
        )
    _require(len(records) == page["parsed"] == page["dom_cards"], "Не совпадает состав страницы")
    return records


class Journal(p.BrowserChannel):
    """Вместо IPC читаем один сохранённый результат страницы, без генерации HTML."""

    def __init__(self, sections, network):
        super().__init__(None, None, network)
        self.pages = [(section, page) for section in sections for page in section["pages"]]
        self.position = 0

    async def request(self, **request):
        _require(self.position < len(self.pages), "Нет следующей страницы в журнале")
        section, page = self.pages[self.position]
        _require(
            request
            == dict(action="page", category=section["id"], number=page["no"], target=page["url"]),
            "Другая последовательность переходов",
        )
        _require(
            page["status"] == 200 and page["moscow"] and page["city"] == "Москва",
            "Нет документа Москвы",
        )
        _require(page["extract"] in ("products", "children"), "Неизвестный вид страницы")
        if page["extract"] == "children":
            _require(
                section["parent"] and page["has_children"] and not section["audit"],
                "Не подтверждена навигация",
            )
        self.position += 1
        return dict(
            url=page["url"],
            state=page["extract"],
            total=page["total"],
            next=page["next"],
            items=_records(section, page),
        )


def _point_checks(live, items):
    """Поиск и карточка описывают уже учтённые коды. Не добавляем их в каталог."""
    entries = [*live["search"]["items"], live["card"]["item"]]
    result = []
    for entry in entries:
        code = entry["product_id"]
        row = items[code]
        specs = {(v["label"], v["value"]) for v in entry["specs"] or []}
        known = {(v["name"], v["value"]) for v in row["param"]}
        result.append(
            dict(
                code=code,
                same_name=entry["title"] == row["name"],
                same_price=row["retail"] is not None
                and Decimal(row["retail"]) == Decimal(str(entry["price_rub"])),
                same_unit=entry["unit"].rstrip(".") == row["unit"].rstrip("."),
                same_path=urlsplit(entry["url"]).path == urlsplit(row["url"]).path,
                pairs=len(specs) if specs else None,
                common=len(specs & known) if specs and known else None,
                only_card=sorted(specs - known) if specs and known else None,
            )
        )
    return result


async def replay(data, registry):
    meta, categories = registry
    sections = data["sections"]
    _require(data["registry"]["sha256"] == meta["sha256"], "Другая версия реестра")
    _require(
        tuple(x["id"] for x in sections) == CONTROL,
        "Нужны четыре контрольных раздела в исходном порядке",
    )
    live = data["live"]
    _require(
        live["city_code"] == "msk" and live["state"]["city"] == "Москва", "Не подтверждена Москва"
    )
    selected = {c.external_id: c for c in categories}
    network = p.Network(5)
    channel = Journal(sections, network)
    checkpoints = {}
    records = defaultdict(list)

    async def save(key, entry, rows):
        _require(entry["state"] != "error", entry.get("error"))
        section, page = channel.pages[channel.position - 1]
        _require(
            section["id"] == key and entry["number"] == page["no"],
            "Нарушена связь страницы и раздела",
        )
        for row in rows:
            # Время загрузки берём из исходного журнала, не из часов воспроизведения.
            row["observed_at"] = page["utc"]
            records[row["code"]].append(row)

    await p.Crawl(network, "Москва", save).run(
        [channel], [selected[k] for k in CONTROL], checkpoints
    )
    _require(channel.position == len(channel.pages), "Пропущены страницы")
    source = [r for s in sections for r in s["audit"]]
    _require(
        len(source) == len(records) and {r["code"] for r in source} == records.keys(),
        "Дубли или потеря кодов",
    )
    items = {code: p.consolidate(group) for code, group in records.items()}
    fields = {}
    for i, original in enumerate(source, 1):
        code = original["code"]
        row = p.row(items[code], i, {"price_region": "Москва"})
        values = row["values"]
        expected = dict(
            name=original["name"],
            sku=code,
            unit=original["unit"],
            price_unit=original["unit"],
            price_quantity=original["qty"],
            retail_price=original["retail"],
            listed_price=original["retail"],
        )
        pairs = next(
            (x["param"] for section in sections for x in section["examples"] if x["code"] == code),
            None,
        )
        diff = [k for k, v in expected.items() if values.get(k) != v]
        if pairs is not None and pairs != row["raw"]["param"]:
            diff.append("param")
        fields[code] = dict(
            differences=diff,
            recorded_pairs=original["spec_count"],
            compared_pairs=len(pairs) if pairs is not None else None,
            retail=original["retail"],
        )
    return dict(
        mode="offline_output_reconstruction",
        original_html=False,
        original_api_responses=False,
        version=p.VERSION,
        project_a=data["project"]["sha"],
        connector_a=data["source"]["sha"],
        registry=meta["sha256"],
        date=live["utc_start"],
        chronology=[
            (e["at"], e["phase"], e["role"], e["status"]) for e in live["network"]["events"]
        ],
        counts={k: sum(len(entry["codes"]) for entry in steps) for k, steps in checkpoints.items()},
        pages=channel.position,
        rows=len(source),
        unique=len(items),
        retail=sum(x["retail"] is not None for x in source),
        missing=[x["code"] for x in source if x["retail"] is None],
        recorded_pairs=sum(x["recorded_pairs"] for x in fields.values()),
        compared_pairs=sum(x["compared_pairs"] or 0 for x in fields.values()),
        differences=[k for k, v in fields.items() if v["differences"]],
        fields=fields,
        points=_point_checks(live, items),
    ), list(items.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journal", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    folder = args.output.resolve()
    _require(
        folder.is_relative_to(Path(".tmp/reports").resolve()),
        "Укажите новый каталог в .tmp/reports",
    )
    raw = args.journal.read_bytes()
    report, items = asyncio.run(replay(json.loads(raw), p.registry()))
    report["input_sha256"] = hashlib.sha256(raw).hexdigest()
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name, obj in (("compare", report), ("sample", items)):
        with (folder / f"{name}.json").open("x", encoding="utf-8") as file:
            json.dump(obj, file, ensure_ascii=False, indent=2)
    print(
        json.dumps(
            {k: v for k, v in report.items() if k not in ("fields", "points", "chronology")},
            ensure_ascii=False,
        )
    )
    if report["differences"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
