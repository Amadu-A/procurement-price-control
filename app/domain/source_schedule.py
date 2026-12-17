# app/domain/source_schedule.py
"""Расписание источника в местном времени и моменты выполнения в UTC."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo


def next_check(source, now: datetime, timezone: str) -> datetime | None:
    """Пропускает уже прошедшие слоты, включая второй час при переводе часов назад."""
    hours = source["refresh_interval_hours"]
    if not hours:
        return None
    if hours not in (24, 168):
        return now + timedelta(hours=hours)
    zone = ZoneInfo(timezone)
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
