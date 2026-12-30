# app/cli.py
"""Первичный импорт, диагностика и запуск импорта локального прайса."""

import argparse
import asyncio
import json
import shutil
from datetime import date, datetime
from pathlib import Path
from time import monotonic
from urllib.request import urlopen
from uuid import UUID, uuid4

from app import term_cli
from app.application.vi_openapi import BASE, profile
from app.composition.container import Container
from app.infrastructure.database import (
    adl_registration,
    catalog_review,
    cnp_registration,
    currencies,
    fiztech,
    ldrf_registration,
    metallservis_registration,
    ridan_registration,
)
from app.infrastructure.database.characteristics import backfill, inventory
from app.infrastructure.database.conflict_review import apply_source_updates
from app.infrastructure.messaging import check
from app.infrastructure.storage import safe_name
from app.settings import Settings


def output(value) -> None:
    print(json.dumps(value, ensure_ascii=False, default=str), flush=True)


async def wait(container: Container, ident: UUID, seconds: int) -> int:
    end = monotonic() + seconds
    print(
        f"Задание {ident}. Проверка: bash scripts/compose.sh exec -T procurement-api python -m app.cli job {ident}",
        flush=True,
    )
    while True:
        job = await container.jobs.get(ident)
        if job["status"] in {"succeeded", "failed"} or monotonic() >= end:
            output(job)
            return 0 if job["status"] == "succeeded" else 1 if job["status"] == "failed" else 2
        await asyncio.sleep(2)


async def configure_supplier_profiles(container: Container) -> None:
    """Применяет политику источников и настройки известных форматов через обычное сохранение."""
    for adapter in container.listing_adapters.values():
        await adapter.register()
    for ident in await container.catalog.online_source_ids():
        source = await container.catalog.get_source(ident)
        if (
            source["adapter"] in {"fiztech", "adl", "ldrf", "cnp", "ridan", "metallservis"}
            or source["adapter"] in container.listing_adapters
        ):
            continue
        prepared = await container.connections.prepare(source, {})
        if source["config"] != prepared.values["config"]:
            await container.catalog.change_source(
                prepared, "bootstrap", supplier_id=source["supplier_id"]
            )


async def execute(args) -> int:
    settings = Settings()
    if args.command == "health":
        with urlopen(f"http://127.0.0.1:{settings.api_port}/health/ready", timeout=10) as response:
            return 0 if response.status == 200 else 1
    if args.command == "broker":
        await check(settings)
        return 0
    container = Container(settings)
    try:
        if args.command == "characteristics":
            output(await term_cli.execute(container, args))
            return 0
        if args.command == "cbr":
            output(
                await currencies.status(
                    container.engine,
                    args.day or currencies.today(),
                    request=args.action == "request",
                )
            )
            return 0
        if args.command == "ridan" and args.action == "restore":
            from app.infrastructure.database.ridan_state import restore

            output({"job_id": await restore(container.jobs, args.ident, args.series)})
            return 0
        if args.command == "kipa":
            from app.infrastructure.database.kipa_import import restore as restore_kipa

            output({"job_id": await restore_kipa(container.jobs, args.ident)})
            return
        if args.command in {"cnp", "ridan", "metallservis"}:
            if args.action == "restore":
                from app.infrastructure.database.metallservis_import import (
                    restore as restore_metallservis,
                )

                output({"job_id": await restore_metallservis(container.jobs, args.ident)})
                return 0
            registration = {
                "cnp": cnp_registration,
                "ridan": ridan_registration,
                "metallservis": metallservis_registration,
            }[args.command]
            if args.action == "register":
                output(await registration.register(container.jobs, settings.supplier_timezone))
            else:
                output(await registration.status(container.jobs))
            return 0
        if args.command == "ldrf":
            if args.action == "register":
                output(
                    await ldrf_registration.register(
                        container.jobs, settings.supplier_timezone, start=not args.no_start
                    )
                )
            elif args.action in {"accept", "rollback"}:
                output(
                    {"job_id": await ldrf_registration.replay(container, args.action, args.ident)}
                )
            else:
                output(await ldrf_registration.status(container.jobs))
            return 0
        await container.terms.pin()
        if args.command == "catalog-review":
            output(await catalog_review.execute(container, args, output))
            return 0
        if args.command == "vi-products":
            if args.action == "reconcile":
                output(await container.offer_prices.reconcile_returned(args.source_id))
                return 0
            output(
                await container.vi_sync.command(
                    args.source_id,
                    args.action,
                    skus=args.sku,
                    first=args.first,
                    boundary=args.stop_after,
                    cycle_id=args.cycle,
                    matrix=args.matrix,
                )
            )
            return 0
        if args.command == "adl":
            if args.action == "register":
                output(
                    {
                        "supplier_id": await adl_registration.register(
                            container.jobs, settings.supplier_timezone
                        )
                    }
                )
            elif args.action == "report":
                output(await container.adl.report())
            elif args.action == "rate":
                output(await container.adl.rate())
            else:
                output(
                    {
                        "job_id": await container.adl.enqueue(
                            args.action, args.series, args.line_id, args.target
                        )
                    }
                )
            return 0
        if args.command == "fiztech":
            if args.action == "register":
                output(
                    {
                        "supplier_id": await fiztech.register(
                            container.jobs, settings.supplier_timezone
                        )
                    }
                )
                return 0
            if not args.series:
                raise ValueError("Укажите серию ФИЗТЕХ")
            ident = await fiztech.replay(container, args.series, args.action)
            output({"job_id": ident})
            return 0
        if args.command == "connect-vi-openapi":
            config = profile(BASE, {"quote_skus": args.quote_sku})
            output(
                {
                    "source_id": await container.catalog.connect_vi(
                        args.source_id, config["quote_skus"]
                    )
                }
            )
        elif args.command == "enrich-characteristics":
            if args.action == "start":
                output(
                    await container.enrichment_jobs.start(args.limit, args.supplier, args.sample)
                )
            else:
                output(
                    await container.enrichment_jobs.control(
                        args.action,
                        args.job_id,
                        auto=args.auto,
                        retry_failed=getattr(args, "retry_failed", False),
                    )
                )
        elif args.command == "characteristic-inventory":
            output(await inventory(container.engine, args.output))
        elif args.command == "normalize-characteristics":
            output(
                await backfill(
                    container.engine, settings.data_dir / "characteristics", args.batch_size
                )
            )
        elif args.command == "apply-source-updates":
            output(await apply_source_updates(container.import_store, args.batch_size, output))
        elif args.command == "restore-vi-prices":
            output(await container.offer_prices.restore(args.source_id, settings.import_batch_size))
        elif args.command == "merge-products":
            output(await container.identity.run(apply=args.apply))
        elif args.command == "job":
            output(await container.jobs.get(args.id))
        elif args.command == "report":
            output(
                {
                    "counts": await container.catalog.totals(),
                    **await container.catalog.audit(),
                    "price_lists": await container.catalog.snapshots(None),
                }
            )
        elif args.command in {"bootstrap", "refresh-santech", "import-santech"}:
            if args.command == "bootstrap" and not settings.bootstrap_santech:
                await configure_supplier_profiles(container)
                await fiztech.register(container.jobs, settings.supplier_timezone)
                await adl_registration.register(container.jobs, settings.supplier_timezone)
                return 0
            source = await container.catalog.bootstrap(settings.santech_publication_url)
            if args.command == "bootstrap":
                await configure_supplier_profiles(container)
                await fiztech.register(container.jobs, settings.supplier_timezone)
                await adl_registration.register(container.jobs, settings.supplier_timezone)
            if args.command == "import-santech":
                file = args.file
                if (
                    file.suffix.lower() != ".xlsx"
                    or not 0 < file.stat().st_size <= settings.upload_max_bytes
                ):
                    raise ValueError("Нужен допустимый файл XLSX")
                job_id = uuid4()
                target = container.storage.staging(job_id)
                try:
                    shutil.copyfile(file, target)
                    ident = await container.jobs.enqueue(
                        source,
                        "cli",
                        job_id=job_id,
                        filename=safe_name(file.name),
                        received_at=args.received_at,
                    )
                except BaseException:
                    target.unlink(missing_ok=True)
                    raise
            else:
                ident = await container.jobs.enqueue(
                    source, "cli", bootstrap=args.command == "bootstrap"
                )
            if ident is not None:
                return await wait(container, ident, settings.bootstrap_wait_seconds)
            output(await container.catalog.totals())
        return 0
    finally:
        await container.engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="command", required=True)
    term_cli.configure(modes)
    catalog_review.configure(modes)
    products = modes.add_parser("vi-products", help="Дополнение принятого XML без скачивания файла")
    products.add_argument(
        "action",
        choices=(
            "start",
            "status",
            "pause",
            "resume",
            "cancel",
            "rollback",
            "reconcile",
            "replan",
            "restore-plan",
            "roots",
            "return-leaves",
            "adaptive",
        ),
    )
    products.add_argument("source_id", type=UUID)
    products.add_argument("--matrix", type=UUID, help="Сохранённые парные пробы для adaptive")
    products.add_argument("--cycle", type=UUID, help="UUID цикла для адресного отката")
    products.add_argument("--sku", action="append", default=[])
    products.add_argument("--first", help="Приоритет точного имени листа при переводе плана")
    products.add_argument(
        "--stop-after", type=int, help="Пауза после указанного числа страниц цикла"
    )
    cbr = modes.add_parser("cbr", help="Курсы ЦБ на московскую дату")
    cbr.add_argument("action", choices=("status", "request"))
    cbr.add_argument("--day", type=date.fromisoformat)
    modes.add_parser("cnp").add_argument("action", choices=("register", "status"))
    metal = modes.add_parser("metallservis").add_subparsers(dest="action", required=True)
    metal.add_parser("register")
    metal.add_parser("status")
    metal.add_parser("restore").add_argument("ident", type=UUID, metavar="price_list_id")
    kipa = modes.add_parser("kipa").add_subparsers(dest="action", required=True)
    kipa.add_parser("restore").add_argument("ident", type=UUID, metavar="price_list_id")
    ridan = modes.add_parser("ridan").add_subparsers(dest="action", required=True)
    ridan.add_parser("register")
    ridan.add_parser("status")
    restore = ridan.add_parser("restore")
    restore.add_argument("ident", type=UUID, metavar="price_list_id")
    restore.add_argument("series")
    ldrf = modes.add_parser("ldrf").add_subparsers(dest="action", required=True)
    ldrf.add_parser("status")
    ldrf.add_parser("register").add_argument(
        "--no-start", action="store_true", help="Зарегистрировать ЛД без немедленного экспорта"
    )
    ldrf.add_parser("accept").add_argument("ident", type=UUID, metavar="job_id")
    ldrf.add_parser("rollback").add_argument("ident", type=UUID, metavar="price_list_id")
    adl = modes.add_parser("adl")
    adl.add_argument(
        "action",
        choices=(
            "register",
            "refresh",
            "resume",
            "report",
            "force",
            "rollback",
            "rate",
            "bind",
            "end",
            "unbind",
        ),
    )
    adl.add_argument("series", nargs="?")
    adl.add_argument("line_id", nargs="?")
    adl.add_argument("target", nargs="?")
    factory = modes.add_parser("fiztech")
    factory.add_argument("action", choices=("register", "reparse", "rollback"))
    factory.add_argument("series", nargs="?", choices=tuple(fiztech.SERIES))
    for name in ("health", "broker", "bootstrap", "refresh-santech", "report"):
        modes.add_parser(name)
    modes.add_parser(
        "apply-source-updates", help="Применить отложенные коды принятых прайсов"
    ).add_argument("--batch-size", type=int, default=500)
    modes.add_parser("merge-products", help="Диагностика консолидации каталога").add_argument(
        "--apply", action="store_true", help="Применить проверенный в транзакции план"
    )
    vi = modes.add_parser(
        "connect-vi-openapi", help="Подключить официальный каталог у существующего поставщика"
    )
    vi.add_argument("source_id", type=UUID)
    vi.add_argument("--quote-sku", action="append", default=[])
    modes.add_parser(
        "restore-vi-prices", help="Восстановить цены из принятых наблюдений PostgreSQL"
    ).add_argument("source_id", type=UUID)
    modes.add_parser(
        "normalize-characteristics", help="Возобновить обработку сохранённых параметров"
    ).add_argument("--batch-size", type=int, default=500)
    modes.add_parser(
        "characteristic-inventory", help="Обследовать сохранённые параметры в JSONL"
    ).add_argument("--output", required=True, type=Path)
    modes.add_parser("job").add_argument("id", type=UUID)
    actions = modes.add_parser(
        "enrich-characteristics", help="Фоновое извлечение характеристик карточек"
    ).add_subparsers(dest="action", required=True)
    start = actions.add_parser("start", help="Зарегистрировать задание и вернуть управление")
    start.add_argument("--limit", type=int, help="Максимум карточек для этого задания")
    start.add_argument("--supplier", type=UUID, help="UUID поставщика")
    start.add_argument(
        "--sample",
        action="store_true",
        help="Равномерно выбрать изделия разных категорий в пределах --limit",
    )
    for name in ("status", "pause", "resume"):
        action = actions.add_parser(name)
        action.add_argument("--job-id", type=UUID)
        action.add_argument(
            "--auto", action="store_true", help="Задание вновь импортированных карточек"
        )
        if name == "resume":
            action.add_argument(
                "--retry-failed",
                action="store_true",
                help="Повторить технически неуспешные позиции",
            )
    import_santech = modes.add_parser("import-santech")
    import_santech.add_argument("file", type=Path)
    import_santech.add_argument("--received-at", type=parse_timestamp)
    return asyncio.run(execute(parser.parse_args()))


def parse_timestamp(text: str) -> datetime:
    try:
        timestamp = datetime.fromisoformat(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError("Ожидается дата и время ISO 8601") from error
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise argparse.ArgumentTypeError("Требуется часовой пояс исходной даты получения")
    return timestamp


if __name__ == "__main__":
    raise SystemExit(main())
