# scripts/check_petrovich_moscow.py
"""Состояние локальной службы. Только явный --sample читает контрольные карточки MCP."""

import argparse
import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

from app.infrastructure.sources import petrovich as p

REPORT = Path(".tmp/reports/petrovich-production")
SOCKET = Path(".runtime/petrovich/browser.sock")


async def ready(path, revision, idle=False):
    for version in [p.VERSION, "petrovich-list-2"] if idle else [p.VERSION]:
        reader, writer = await asyncio.open_unix_connection(path)
        try:
            result = await p.BrowserChannel(reader, writer, p.Network(5)).request(
                action="ready", version=version
            )
        except p.Stop as exc:
            # При обновлении ещё запущен предыдущий обработчик. Только проверка занятости.
            if idle and version == p.VERSION and "Несовместимая версия" in str(exc):
                continue
            raise
        finally:
            writer.close()
            await writer.wait_closed()
        if idle:
            if not result.get("ready") or result.get("busy") is not False:
                raise SystemExit("Браузер занят или не готов")
            return
        meta, _ = p.registry()
        if (
            not result.get("ready")
            or result["registry"] != meta["sha256"]
            or result.get("transport") != p.VERSION
        ):
            raise p.Stop("Ошибка готовности браузера")
        if revision and result.get("revision") != revision:
            raise p.Stop("Ожидание нового обработчика")
        print(json.dumps(result))


async def sample(path):
    network = p.Network(35)
    network.owner = "control"
    start = monotonic()
    trace = dict(
        transport=p.VERSION,
        region="msk",
        coverage=p.mcp.SCOPE,
        limitation=p.mcp.PARTIAL,
        checkpoints=[],
        items=[],
    )

    async def save(key, entry, rows):
        trace["checkpoints"].append(entry)
        trace["items"].extend(rows)

    async def before(action, ident):
        trace["last_action"] = action

    try:
        async with p.tabs(path, network) as pages:
            await p.Crawl(network, "Москва", save, before=before).run(pages, [], {})
        if any(m["state"] == "error" for m in trace["checkpoints"]):
            raise p.SourceFormatError("Не все карточки прошли сверку")
        trace["status"] = "control_only"
    except (p.SourceAccessError, p.SourceFormatError) as error:
        trace.update(status="stopped", reason=str(error), http=error.http_status)
        raise
    finally:
        trace.update(seconds=round(monotonic() - start, 3), network=dict(network.report))
        REPORT.mkdir(mode=0o700, parents=True, exist_ok=True)
        (REPORT / "mcp.json").write_text(
            json.dumps(trace, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(trace["status"], len(trace["items"]), REPORT / "mcp.json")


def confirm_access():
    """Оператор подтвердил разрешение поставщика. Сам по себе флаг ничего не запускает."""
    import fcntl

    marker = SOCKET.parent.parent / "petrovich-access.json"
    with (marker.parent / "petrovich-deploy.lock").open("a") as guard:
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Есть активный сеанс или развёртывание") from None
        if not marker.is_file():
            raise SystemExit("Нет сохранённого отказа")
        record = json.loads(marker.read_text())
        if record.get("retry_at") and datetime.fromisoformat(record["retry_at"]) > datetime.now(
            UTC
        ):
            raise SystemExit("Не истёк Retry-After поставщика")
        marker.unlink()
        print("Разрешение подтверждено оператором. Обновление не запускалось.")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--revision")
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument("--sample", action="store_true")
    mode.add_argument("--idle", action="store_true")
    mode.add_argument(
        "--confirm-access",
        action="store_true",
        help="Только после разрешения поставщика снять локальную паузу без сетевых обращений",
    )
    args = cli.parse_args()
    if args.confirm_access:
        return confirm_access()
    try:
        asyncio.run(sample(SOCKET) if args.sample else ready(SOCKET, args.revision, args.idle))
    except (p.SourceAccessError, p.SourceFormatError) as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
