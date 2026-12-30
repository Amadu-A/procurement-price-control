# app/domain/source_schedule.py
"""Расписание источника в местном времени и моменты выполнения в UTC."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.domain import kipa
from app.domain.cnp import activation

PETROVICH = "petrovich"
MOSCOW_TIMEZONE = "Europe/Moscow"


def listing_parameters(source) -> dict:
    """Версия обхода связывает продолжение и восстановление с текущим профилем."""
    params = {"listing": True, "retry_revision": source["revision"]}
    if source["adapter"] == PETROVICH:
        config = source["config"]
        if config.get("listing_mode") == "registry":
            params["coverage"] = "registry"
            params["city_code"] = "msk"
        params.update(
            parser_version=config.get("parser_version"),
            registry_sha256=config["registry"]["sha256"],
            price_region=config["price_region"],
        )
    return params


def current_listing(source, job) -> bool:
    """Прежний плановый отказ и старое задание не открывают доступ к новому обходу."""
    if not source["config"].get("listing") or not job["parameters"].get("listing"):
        return False
    if source["adapter"] == PETROVICH:
        if not source["config"].get("parser_version"):
            return False
        if job["actor"] != "operator" and not (
            job["actor"] == "scheduler" and source["config"].get("listing_activated") is True
        ):
            return False
    return all(job["parameters"].get(k) == v for k, v in listing_parameters(source).items())


def activates_weekly(source, job, report) -> bool:
    """Только полная публикация по инициативе оператора включает календарь."""
    config = source["config"]
    if source["adapter"] != PETROVICH or config.get("listing_activated") is True:
        return False
    registry = config["registry"]
    return bool(
        job["actor"] == "operator"
        and current_listing(source, job)
        and (
            config.get("listing_mode") != "registry"
            or (
                report.get("reconciled") is True
                and report.get("elapsed_seconds", 604800) < 604800
                and report.get("cards_published") == report.get("unique_codes")
            )
        )
        and report.get("coverage", "registry") == "registry"
        and report.get("incomplete") is False
        and report.get("failed_categories") == 0
        and report.get("categories") == report.get("completed") == registry["categories"]
        and report.get("registry", {}).get("sha256") == registry["sha256"]
        and report.get("product_rows", 0) > 0
        and (report.get("price_list_id") or report.get("unchanged_file"))
    )


def expired_checkpoint(entry: dict, now: datetime) -> bool:
    """Неизвестное время наблюдения не позволяет безопасно продолжить снимок."""
    try:
        observed = datetime.fromisoformat(entry["observed_at"])
    except (KeyError, TypeError, ValueError):
        return True
    return observed.tzinfo is None or observed <= now - timedelta(days=7)


def schedule_timezone(source, timezone: str) -> str:
    """Календарь ЛД хранит свою зону, чтобы смена зоны сервиса не двигала слот."""
    if source.get("adapter") == PETROVICH:
        return MOSCOW_TIMEZONE
    if kipa.matches(source) or source.get("adapter") in {"ldrf", "cnp", "ridan", "metallservis"}:
        return (source.get("config") or {}).get("schedule_timezone") or (
            MOSCOW_TIMEZONE if timezone == MOSCOW_TIMEZONE else "UTC"
        )
    return timezone


def next_check(source, now: datetime, timezone: str) -> datetime | None:
    """Пропускает уже прошедшие слоты, включая второй час при переводе часов назад."""
    hours = source["refresh_interval_hours"]
    if not hours:
        return None
    slot = _slot(source, now, timezone, hours)
    adapter = source.get("adapter")
    if adapter in {"cnp", "ridan"} and (
        stamp := (source.get("config") or {}).get(f"{adapter}_pending")
    ):
        start = activation(stamp)
        if start > now:
            return min(slot, start)
    return slot


def _slot(source, now: datetime, timezone: str, hours: int) -> datetime:
    if hours not in (24, 168):
        return now + timedelta(hours=hours)
    zone = ZoneInfo(schedule_timezone(source, timezone))
    day = now.astimezone(zone).date()
    if hours == 168:
        day += timedelta(days=(source["refresh_weekday"] - day.weekday()) % 7)
    clock = time.fromisoformat(source["refresh_time"])
    target = datetime.combine(day, clock, zone)
    if target.astimezone(UTC) <= now:
        target += timedelta(days=hours // 24)
    return target.astimezone(UTC)


def retry_time(attempt: int, now: datetime, retry_after: float) -> datetime | None:
    """Не держим очередь при запрете свыше суток и никогда не повторяем раньше разрешения."""
    if not 1 <= attempt <= 2 or retry_after > 86400:
        return None
    return now + timedelta(seconds=max((60, 300)[attempt - 1], retry_after))
