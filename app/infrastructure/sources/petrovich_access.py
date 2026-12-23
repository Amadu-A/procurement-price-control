# app/infrastructure/sources/petrovich_access.py
"""Служба публикует только обезличенное состояние. Контейнеры читают его без прав записи."""

import json
from datetime import UTC, datetime
from pathlib import Path

PUBLIC = Path("/run/ppc-petrovich-state/access.json")


def project(marker: Path) -> None:
    target = marker.parent / "petrovich-state"
    target.mkdir(exist_ok=True)
    target.chmod(0o755)
    record = json.loads(marker.read_text(encoding="utf-8")) if marker.exists() else {}
    state = {k: record.get(k) for k in ("status", "observed_at", "retry_at")}
    state["hold"] = bool(record)
    part = target / "access.new"
    part.write_text(json.dumps(state), encoding="utf-8")
    part.chmod(0o644)
    part.replace(target / "access.json")


def notice() -> str:
    try:
        record = json.loads(PUBLIC.read_text(encoding="utf-8"))
        if record["hold"] is False:
            return ""
        status = record.get("status")
        if status == 429 and record.get("retry_at"):
            until = datetime.fromisoformat(record["retry_at"])
            if until <= datetime.now(UTC):
                return ""
            return f"Пауза HTTP 429 до {until.astimezone(UTC):%d.%m.%Y %H:%M:%S} UTC."
        http = f" HTTP {status}" if isinstance(status, int) else ""
        return f"Пауза после отказа{http}. Требуется подтверждение доступа от поставщика."
    except (OSError, ValueError, KeyError, TypeError):
        return "Не удалось проверить сохранённую паузу Петровича."
