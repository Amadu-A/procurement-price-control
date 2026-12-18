# app/kimi_comparison.py
"""Парная проверка только пяти публичных строк. По умолчанию воспроизводит запись без сети."""

import argparse
import asyncio
import gzip
import json
import os
from collections import Counter
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from uuid import NAMESPACE_URL, uuid5

from app.application.kimi_cards import verify
from app.application.kimi_meter import amounts, reservation
from app.application.kimi_port import KimiError, query
from app.application.source_ports import SourceAccessError
from app.application.specification_online import inputs
from app.composition.container import Container
from app.domain.catalog import fingerprint
from app.domain.characteristics import Dictionary, install
from app.domain.specification_online import now
from app.infrastructure.database.term_registry import snapshot
from app.infrastructure.kimi import KimiClient, _parse_basic, _parse_search
from app.infrastructure.seller_pages import parse
from app.infrastructure.specification_web import load_page
from app.presentation.onec_kit import build_sha
from app.settings import Settings

ROOT = Path(".tmp/reports/kimi-pairs")
MODES = ("responses_lite", "search_basic")
LIMIT = Decimal("0.50")
REGION = "Москва и Московская область"
ITEMS = (
    ("Болт М20х80 ГОСТ 7798-70 8.8", "10", "шт."),
    (
        "Гайка шестигранная STARFIX М20 цинк класс прочности 10.0 ГОСТ 5927-70 25 кг SM-54808-25",
        "25",
        "кг",
    ),
    ("Провод (питание) КВВГнгLS 3х1,5", "100", "м"),
    ("Кран шаровой латунный 3-х ходовой для установки манометра Ду15 Ру25 Aquasfera", "2", "шт."),
    ("Рым-болт М20 DIN 580 для подъёма НКУ", "2", "шт."),
)


def write(path: Path, data):
    staging = path.with_suffix(".part")
    staging.write_text(json.dumps(data, ensure_ascii=False, default=str, allow_nan=False), "utf8")
    staging.replace(path)


def read(path: Path):
    return json.loads(path.read_bytes())


def rows():
    return [
        dict(name=name, quantity=q, unit=u, article="", brand="", note="", row_id=i, automatic={})
        for i, (name, q, u) in enumerate(ITEMS)
    ]


async def prepare(container, root):
    """Фиксируем словарь, вход и одно штатное извлечение до первого поиска."""
    path = root / "experiment.json"
    if path.exists():
        return read(path)
    async with container.engine.connect() as conn:
        registry = await snapshot(conn)
    write(root / "dictionary.json", registry)
    d = Dictionary.from_snapshot(read(root / "dictionary.json"))
    install(d)
    source = rows()
    features = {}

    async def save():
        write(root / "features.json", features)

    await container.spec_names.extract(source, features, save)
    for row in source:
        row["row_id"] = str(row["row_id"])
        row["facts"] = features[row["row_id"]]["verified"]
    result = dict(
        sha=build_sha(),
        revision=d.revision,
        version=d.version,
        region=REGION,
        rows=source,
        inputs_hash=fingerprint(ITEMS),
        created=now(),
    )
    write(path, result)
    return result


class RecordedClient(KimiClient):
    """Сохраняем исходную выдачу для повторного разбора без заголовков и рассуждений."""

    async def _request(self, body=None, *, basic=False):
        data = await super()._request(body, basic=basic)
        if body is not None:
            value = {
                k: v
                for k, v in data.items()
                if k
                in {
                    "status",
                    "usage",
                    "search_results",
                    "_bytes",
                    "_request_id",
                    "incomplete_details",
                }
            }
            if not basic:
                value["output"] = [
                    v
                    for v in data.get("output", [])
                    if isinstance(v, dict) and v.get("type") in ("message", "web_search_call")
                ]
            if self._key in json.dumps(value, ensure_ascii=False):
                raise KimiError("invalid", "Содержимое отклонено")
            write(self.record, value)
        return data


class Snapshots:
    """Ровно одна загрузка страницы на пару, в том числе при отказе сайта."""

    def __init__(self, root, number, settings, live):
        self.root, self.number, self.settings, self.live = root, number, settings, live

    async def page(self, link, region, metrics, *, fresh=False):
        name = str(self.number) + "-" + fingerprint(link)
        info = self.root / (name + ".json")
        body = info.with_suffix(".gz")
        if not info.exists():
            if not self.live:
                raise SourceAccessError("Нет записи страницы")
            meta = dict(url=link, checked_at=now())
            try:
                raw = await asyncio.to_thread(load_page, link, self.settings)
                meta["final"] = raw["final"]
                body.write_bytes(gzip.compress(raw["body"].encode()))
            except SourceAccessError as exc:
                meta["status"] = exc.http_status
                meta["error"] = next(
                    (
                        s
                        for s in (
                            "robots.txt",
                            "проверка сайта",
                            "размер",
                            "частоту",
                            "не является публичным",
                        )
                        if s in str(exc)
                    ),
                    "Ошибка доступа",
                )
            except Exception:
                meta["error"] = "Ошибка доступа"
            write(info, meta)
        meta = read(info)
        if "error" in meta:
            failure = SourceAccessError(meta["error"], meta.get("status"))
            failure.checked_at = meta["checked_at"]
            raise failure
        return parse(gzip.decompress(body.read_bytes()).decode(), meta["final"], meta["checked_at"])


def prices(metrics, s, mode):
    a, b = amounts(metrics, s, mode)
    return dict(search=str(a), model=str(b), usd=str(a + b))


async def attempt(client, payload, mode, root, number, guard):
    """Метка O_EXCL остаётся даже после падения или пересоздания контейнера."""
    path = root / f"{number}-{mode}.json"
    marker = guard / path.name
    if path.exists():
        return read(path)
    reserve = reservation(client.settings, mode, payload)
    item = dict(
        mode=mode,
        number=number,
        query=query(payload),
        started=now(),
        reserve=str(reserve),
        unknown=True,
        metrics={},
        error="Исход неизвестен",
        usd="0",
    )
    with marker.open("x", encoding="utf8") as file:
        json.dump(item, file, ensure_ascii=False)
        file.flush()
        os.fsync(file.fileno())
    write(path, item)
    start = perf_counter()
    client.record = root / f"{number}-{mode}-raw.json"
    try:
        result = await (client.basic(payload) if mode == MODES[1] else client.lite(payload))
        item.update(
            error=None,
            request_id=result.get("request_id"),
            metrics=result["metrics"],
            errors=result["errors"],
            hits=result["offers"],
        )
    except KimiError as exc:
        item.update(
            error=exc.code,
            metrics=exc.metrics,
            request_id=getattr(exc, "request_id", None),
            hits=[],
            errors=[str(exc)],
        )
    item.update(
        seconds=round(perf_counter() - start, 4),
        unknown=bool(item["metrics"].get("unknown_cost")),
        **prices(item["metrics"], client.settings, mode),
    )
    write(path, item)
    return item


async def evaluate(root, number, row, entry, pages):
    mode = entry["mode"]
    raw = root / f"{number}-{mode}-raw.json"
    hit = entry.get("hits", [])
    started = perf_counter()
    if raw.exists():
        data = read(raw)
        try:
            hit = (_parse_basic(data) if mode == MODES[1] else _parse_search(data))["offers"]
        except KimiError:
            hit = []
    stats = dict(metrics=Counter(), errors=[], pages=[], audit_all=True)
    job = dict(id=str(uuid5(NAMESPACE_URL, "kimi:pair:" + str(number))), parameters={})
    result = await verify(pages, job, row, REGION, hit, stats)
    return dict(
        entry,
        hits=hit,
        pages=stats["pages"],
        issues=stats["errors"],
        choices=[{k: v for k, v in choice.items() if k != "_kimi"} for choice in result],
        processing_seconds=round(perf_counter() - started, 4),
    )


async def collect(root, guard, experiment, client, live):
    """Единый бюджет на обе стороны. Ни одного повтора неизвестной попытки."""
    s = client.settings if live else None
    output = []
    cost = Decimal(0)
    count = 0
    stop = None
    before = after = None
    if live:
        before = (await client.balance())["available_balance"]
        if before is None:
            raise RuntimeError("Не удалось сверить баланс")
        write(root / "before.json", before)
        ceiling = min(LIMIT, Decimal(str(s.kimi_max_cost_usd)), Decimal(before))
    for number, row in enumerate(experiment["rows"], 1):
        payload = inputs(row, REGION)
        order = MODES if number % 2 else MODES[::-1]
        if live and (
            count + 2 > 10 or cost + sum(reservation(s, m, payload) for m in order) > ceiling
        ):
            stop = "Остаток меньше резерва пары или достигнут лимит вызовов"
            break
        both = []
        for mode in order:
            path = root / f"{number}-{mode}.json"
            if live:
                if cost + reservation(s, mode, payload) > ceiling or count >= 10:
                    stop = "Недостаточный остаток"
                    break
                entry = await attempt(client, payload, mode, root, number, guard)
                count += entry["metrics"].get("requests", 1)
                cost += Decimal(entry["reserve"] if entry["unknown"] else entry["usd"])
            elif path.exists():
                entry = read(path)
            else:
                continue
            both.append(entry)
            if live and (
                entry["unknown"]
                or entry["error"] in ("quota", "not_configured", "auth", "rate", "model", "invalid")
            ):
                stop = "Приостановлено после ошибки или неизвестного списания"
                break
        pages = Snapshots(root, number, s, live)
        for entry in both:
            output.append(await evaluate(root, number, row, entry, pages))
        write(root / ("live.json" if live else "reanalysis.json"), output)
        if stop:
            break
    if live:
        after = (await KimiClient(s, transport=client.transport).balance())["available_balance"]
        write(
            root / "account.json",
            dict(
                before=before, after=after, spent_or_reserved=str(cost), stop=stop, attempts=count
            ),
        )
    print("Поисковых запросов", count, "результатов", len(output), "остановка", stop)
    return output


async def main(action):
    root = ROOT
    root.mkdir(exist_ok=True, parents=True, mode=0o700)
    if action == "baseline":
        baseline = read(root / "replay.json")
        print("Записанные результаты", len(baseline), "поисковых запросов", 0)
        return baseline
    if action == "prepare":
        container = Container(Settings())
        try:
            exp = await prepare(container, root)
            print(exp["sha"], exp["revision"], len(exp["rows"]), exp["inputs_hash"])
        finally:
            await container.engine.dispose()
        return
    exp = read(root / "experiment.json")
    if (
        exp["inputs_hash"] != fingerprint(ITEMS)
        or exp["region"] != REGION
        or len(exp["rows"]) != len(ITEMS)
    ):
        raise RuntimeError("Изменились условия эксперимента")
    for row, source in zip(exp["rows"], rows(), strict=True):
        if inputs(row, REGION) != inputs(source, REGION) or row["quantity"] != source["quantity"]:
            raise RuntimeError("Посторонняя позиция")
    install(Dictionary.from_snapshot(read(root / "dictionary.json")))
    if action == "record":
        settings = Settings()
        guard = settings.data_dir / "kimi-private" / "pairs-20261218"
        if (
            exp["sha"] != build_sha()
            or build_sha() == "unversioned"
            or settings.kimi_max_output_tokens != 512
        ):
            raise RuntimeError("Неверная версия или лимит")
        if guard.exists():
            print("Запись уже начиналась. Только локальное воспроизведение")
        else:
            guard.mkdir(mode=0o700, parents=True, exist_ok=False)
            return await collect(root, guard, exp, RecordedClient(settings), True)
    return await collect(root, None, exp, None, False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=("prepare", "record", "replay", "baseline"), default="replay", nargs="?"
    )
    asyncio.run(main(parser.parse_args().action))
