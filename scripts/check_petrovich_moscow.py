# scripts/check_petrovich_moscow.py
"""Состояние локальной службы. Отдельные пробы --compare и --sample без публикации."""

import argparse
import asyncio
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

from app.infrastructure.sources import petrovich as p
from app.infrastructure.sources.petrovich_access import project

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


def confirm_access(reason: str):
    """Оператор подтвердил разрешение поставщика. Сам по себе флаг ничего не запускает."""
    import fcntl
    import pwd

    if not reason.strip() or len(reason) > 250 or not reason.isprintable():
        raise SystemExit("Укажите основание поставщика без секретов, до 250 знаков")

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
        entry = {
            "time": datetime.now(UTC).isoformat(),
            "operator": pwd.getpwuid(os.getuid()).pw_name,
            "reason": reason.strip(),
            "action": "confirm_access",
            "previous_http": record.get("status"),
            "observed_at": record.get("observed_at"),
        }
        journal = marker.with_name("petrovich-access-log.jsonl")
        with os.fdopen(os.open(journal, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600), "a") as out:
            out.write(json.dumps(entry) + "\n")
            out.flush()
            os.fsync(out.fileno())
        marker.unlink()
        project(marker)
        print("Разрешение подтверждено оператором. Обновление не запускалось.")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--revision")
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument("--sample", action="store_true")
    mode.add_argument("--idle", action="store_true")
    mode.add_argument(
        "--compare",
        action="store_true",
        help="В выделенном Chrome сравнить ручной поиск и оригинальные инструменты MCP",
    )
    mode.add_argument(
        "--confirm-access",
        action="store_true",
        help="Только после разрешения поставщика снять локальную паузу без сетевых обращений",
    )
    cli.add_argument("--reason", help="Основание подтверждения доступа, без секретов")
    args = cli.parse_args()
    if args.confirm_access != bool(args.reason):
        cli.error("--confirm-access и --reason используются вместе")
    if args.confirm_access:
        return confirm_access(args.reason)
    if args.compare:
        from scripts.petrovich_comparison import run

        return asyncio.run(run(REPORT))
    try:
        asyncio.run(sample(SOCKET) if args.sample else ready(SOCKET, args.revision, args.idle))
    except (p.SourceAccessError, p.SourceFormatError) as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
