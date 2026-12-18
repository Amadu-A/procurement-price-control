# app/kimi_local.py
"""Воспроизведение пар из архива без ключа, клиента и сети платного поиска."""

import argparse
import asyncio
import csv
import gzip
import os
from collections import Counter
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from time import monotonic, perf_counter
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

import httpx

from app.application.kimi_cards import verify
from app.application.seller_analysis import SellerAnalysis
from app.application.source_ports import SourceAccessError
from app.domain.catalog import fingerprint
from app.domain.characteristics import Dictionary, install
from app.domain.specification_online import now
from app.infrastructure.kimi import KimiClient, _parse_basic, _parse_search
from app.infrastructure.seller_pages import parse
from app.infrastructure.sources.http import PinnedTransport
from app.infrastructure.specification_search import SharedModels
from app.infrastructure.specification_web import Limited, load_page
from app.kimi_comparison import ITEMS, MODES, REGION, ROOT, read, write
from app.settings import Settings

WORK = Path(".tmp/reports/kimi-local-data")


@contextmanager
def restricted(settings, counts, *, fetch=False, vlm=False):
    """Защита только процесса эксперимента. Запрещены также баланс и запасные клиенты."""
    if os.environ.get("MOONSHOT_API_KEY"):
        raise RuntimeError("Уберите ключ из окружения процесса эксперимента")
    local = settings.spec_vlm_url + "/chat/completions" if vlm else None
    if local and urlsplit(local).hostname != "shared-vlm":
        raise RuntimeError("Разрешена только shared-vlm")
    async_transport = httpx.AsyncHTTPTransport.handle_async_request
    vendor = PinnedTransport.handle_request
    direct = httpx.HTTPTransport.handle_request

    def reject(*args, **kwargs):
        counts["blocked"] += 1
        raise AssertionError("Запрещённое обращение в локальном эксперименте")

    def count_provider(host):
        if any(
            host == d or host.endswith("." + d)
            for d in ("moonshot.ai", "moonshot.cn", "kimi.ai", "kimi.com")
        ):
            counts["kimi_requests"] += 1
            reject()

    async def local_only(self, request):
        count_provider(request.url.host)
        if request.method != "POST" or str(request.url) != local:
            reject()
        counts["local_http"] += 1
        return await async_transport(self, request)

    def seller_only(self, request):
        if not fetch or request.method != "GET" or "authorization" in request.headers:
            reject()
        host = request.url.host.lower().rstrip(".")
        count_provider(host)
        return vendor(self, request)

    def public_only(self, request):
        if not fetch or "sni_hostname" not in request.extensions:
            reject()
        count_provider(request.extensions["sni_hostname"])
        counts["seller_http"] += 1
        return direct(self, request)

    with (
        patch.object(KimiClient, "__init__", reject),
        patch.object(KimiClient, "_request", reject),
        patch.object(KimiClient, "balance", reject),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", local_only),
        patch.object(PinnedTransport, "handle_request", seller_only),
        patch.object(httpx.HTTPTransport, "handle_request", public_only),
    ):
        yield
    if counts["blocked"]:
        raise RuntimeError("Эксперимент пытался обратиться к запрещённому провайдеру")


class RecordedModels:
    def __init__(self, work, models, counts):
        self.work, self.models, self.counts = work, models, counts

    async def seller_analysis(self, *args):
        path = self.work / ("local-" + fingerprint(args) + ".json")
        if path.exists():
            self.counts["model_replays"] += 1
            return read(path)
        if not self.models:
            self.counts["missing_recordings"] += 1
            raise RuntimeError("Отсутствует запись локальной модели")
        try:
            value = await self.models.seller_analysis(*args)
        except Exception as exc:
            value = dict(finish="failed", content="", error=type(exc).__name__)
        write(path, value)
        return value


class Archive:
    """Общие снимки на регион, разные выдачи и оценки по потребностям."""

    def __init__(self, root, work, settings):
        self.root, self.work, self.s = root, work, settings
        self.index = {}
        self.cards = {}
        self.until = {}
        self.last = {}
        for path in sorted(root.glob("[1-5]-*.json")):
            if len(path.stem) != 66:
                continue
            meta = read(path)
            if meta.get("url"):
                self.index[meta["url"]] = (path, "archive")

    def snapshot(self, url):
        if url in self.index:
            return self.index[url]
        return self.work / ("page-" + fingerprint(url) + ".json"), "new"

    async def fetch(self, url):
        path, _ = self.snapshot(url)
        if path.exists():
            return
        host = urlsplit(url).hostname.removeprefix("www.")
        await asyncio.sleep(max(0, self.last.get(host, 0) + 1 - monotonic()))
        meta = dict(url=url, checked_at=now())
        try:
            if self.until.get(host, 0) > monotonic():
                raise SourceAccessError("Пауза после ограничения частоты", 429)
            raw = await asyncio.to_thread(load_page, url, self.s)
            meta.update(final=raw["final"], status=200)
            path.with_suffix(".gz").write_bytes(gzip.compress(raw["body"].encode()))
        except Limited as exc:
            self.until[host] = monotonic() + exc.delay
            meta.update(status=429, error="Ограничение частоты")
        except SourceAccessError as exc:
            reason = next(
                (
                    x
                    for x in (
                        "robots.txt",
                        "проверка сайта",
                        "размер",
                        "не является публичным",
                        "частоту",
                        "не является HTML",
                    )
                    if x in str(exc)
                ),
                "Ошибка доступа",
            )
            meta.update(status=exc.http_status, error=reason)
        except Exception as exc:
            meta["error"] = "Сбой получения страницы " + type(exc).__name__
        self.last[host] = monotonic()
        write(path, meta)

    async def page(self, link, region, metrics, *, fresh=False):
        path, _ = self.snapshot(link)
        if not path.exists():
            raise SourceAccessError("Нет записи страницы")
        meta = read(path)
        if meta.get("error"):
            exc = SourceAccessError(meta["error"], meta.get("status"))
            exc.checked_at = meta["checked_at"]
            raise exc
        if link not in self.cards:
            body = gzip.decompress(path.with_suffix(".gz").read_bytes()).decode()
            self.cards[link] = parse(body, meta["final"], meta["checked_at"])
        return self.cards[link]


class Screened:
    def __init__(self, service, by_url):
        self.service, self.by_url = service, by_url

    async def classify(self, row, hits, metrics):
        return [self.by_url[x["url"]] for x in hits]

    async def extract(self, row, card, metrics):
        return await self.service.extract(row, card, metrics)


def hits(root, number, mode):
    path = root / f"{number}-{mode}-raw.json"
    if path.exists():
        data = read(path)
    else:
        with (root.parent / "kinet" / "links.csv").open(
            "r", encoding="utf-8-sig", newline=""
        ) as file:
            rows = [
                dict(url=x["Ссылка"], title=x["Заголовок выдачи"])
                for x in csv.DictReader(file, delimiter=";")
                if int(x["Позиция"]) == number and x["Режим"] == ("A" if mode == MODES[0] else "B")
            ]
        data = dict(
            search_results=rows,
            status="completed",
            output=[dict(type="web_search_call", status="completed", action=dict(sources=rows))],
        )
    return (_parse_search(data) if mode == MODES[0] else _parse_basic(data))["offers"]


def checksums(root):
    return {p.name: sha256(p.read_bytes()).hexdigest() for p in root.iterdir() if p.is_file()}


async def experiment(root, work, settings=None, *, fetch=False, vlm=False):
    if root.resolve() == work.resolve():
        raise ValueError("Исходники открываются только для чтения")
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    exp = read(root / "experiment.json")
    if (
        exp["inputs_hash"] != fingerprint(ITEMS)
        or exp["region"] != REGION
        or len(exp["rows"]) != len(ITEMS)
    ):
        raise ValueError("Другой набор эксперимента")
    install(Dictionary.from_snapshot(read(root / "dictionary.json")))
    original = checksums(root)
    baseline = read(root / "replay.json")
    audit = Counter(kimi_requests=0, kimi_tokens=0, kimi_usd=0, blocked=0)
    records = []
    archive = Archive(root, work, settings)
    target = work / ("run.json" if fetch or vlm else "offline.json")

    def save():
        write(target, dict(sha=exp["sha"], archive=original, counts=audit, results=records))

    with restricted(settings, audit, fetch=fetch, vlm=vlm):
        service = SellerAnalysis(
            RecordedModels(work, SharedModels(settings) if vlm else None, audit)
        )
        for entry in baseline:
            n, mode = entry["number"], entry["mode"]
            row = exp["rows"][n - 1]
            all_hits = hits(root, n, mode)
            addresses = {h["url"]: h for h in all_hits}
            old_hits = [addresses[h["url"]] for h in entry["hits"]]
            records.append(dict(number=n, mode=mode, old=old_hits, full=all_hits, stages={}))
        for phase in ("old_parser", "screen", "old_model", "fetch", "full_parser", "full_model"):
            print(phase, flush=True)
            for record in records:
                start = perf_counter()
                n = record["number"]
                row = exp["rows"][n - 1]
                mode = record["mode"]
                candidates = record["old" if phase.startswith("old") else "full"]
                stats = dict(metrics=Counter(), errors=[], pages=[], search_mode=mode)
                if phase == "screen":
                    labels = await service.classify(row, candidates, stats["metrics"])
                    stats["screening"] = {
                        hit["url"]: v for hit, v in zip(candidates, labels, strict=True)
                    }
                elif phase == "fetch":
                    if fetch:
                        for hit in candidates:
                            if not hit.get("non_product"):
                                await archive.fetch(hit["url"])
                else:
                    model = (
                        Screened(service, record["stages"]["screen"]["screening"])
                        if phase.endswith("model")
                        else None
                    )
                    job = dict(id=str(uuid5(NAMESPACE_URL, "kimi:pair:" + str(n))), parameters={})
                    choices = await verify(
                        archive, job, row, REGION, candidates, stats, analysis=model
                    )
                    stats["choices"] = [
                        {k: v for k, v in c.items() if k != "_kimi"} for c in choices
                    ]
                    for page in stats["pages"]:
                        path, source = archive.snapshot(page["url"])
                        if path.exists():
                            meta = read(path)
                            page.update(
                                snapshot=source,
                                response=meta.get("status", 200 if not meta.get("error") else None),
                                snapshot_at=meta["checked_at"],
                                access_error=meta.get("error"),
                            )
                stats["seconds"] = round(perf_counter() - start, 4)
                record["stages"][phase] = stats
                save()
                print(
                    n,
                    mode,
                    len(candidates),
                    sum(bool(p.get("verified")) for p in stats["pages"]),
                    stats["seconds"],
                    flush=True,
                )
    if original != checksums(root):
        raise RuntimeError("Архив изменился")
    save()
    print(dict(audit))
    if audit["missing_recordings"]:
        raise RuntimeError("Не все ответы локальной модели сохранены")
    return records


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--fetch", action="store_true", help="Получить только отсутствующие страницы продавцов"
    )
    parser.add_argument("--local-vlm", action="store_true", help="Разрешить запросы к shared-vlm")
    args = parser.parse_args()
    settings = Settings(moonshot_api_key="") if args.local_vlm or args.fetch else None
    asyncio.run(experiment(ROOT, WORK, settings, fetch=args.fetch, vlm=args.local_vlm))
