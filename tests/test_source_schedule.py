# tests/test_source_schedule.py
"""Плановые сроки, повторные попытки и изоляция от расчёта спецификаций."""

import socket
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.application.source_ports import SourceAccessError
from app.domain.source_schedule import next_check, retry_time
from app.infrastructure.messaging import destination
from app.infrastructure.sources.http import public_ip, require_ok

NOW = datetime(2026, 12, 17, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("hours", "clock", "weekday", "delta"),
    [
        (24, "03:00", 0, 1440),
        (24, "03:01", 0, 1),
        (168, "03:00", 3, 7 * 1440),
        (168, "05:00", 3, 120),
        (168, "03:10", 0, 4 * 1440 + 10),
        (6, "04:00", 5, 360),
        (0, "03:00", 0, None),
    ],
)
def test_local_calendar(hours, clock, weekday, delta):
    source = dict(refresh_interval_hours=hours, refresh_time=clock, refresh_weekday=weekday)
    expected = NOW + timedelta(minutes=delta) if delta else None
    assert next_check(source, NOW, "Europe/Moscow") == expected


def test_clock_change_preserves_wall_time():
    source = dict(refresh_interval_hours=24, refresh_time="03:00")
    now = datetime(2026, 3, 28, 2, tzinfo=UTC)
    assert next_check(source, now, "Europe/Berlin") == now + timedelta(hours=23)


def test_temporary_response_and_deadline():
    with pytest.raises(SourceAccessError) as error:
        require_ok(httpx.Response(503, headers={"Retry-After": "420"}))
    assert error.value.temporary
    assert retry_time(1, NOW, error.value.retry_after) == NOW + timedelta(seconds=420)
    assert retry_time(1, NOW, 0) == NOW + timedelta(minutes=1)
    assert retry_time(2, NOW, 4) == NOW + timedelta(minutes=5)
    assert retry_time(3, NOW, 0) is None and retry_time(1, NOW, 100000) is None
    assert not SourceAccessError("Отказ", 403).temporary
    assert destination("spec_pricing") != destination("refresh") == destination("upload")


@pytest.mark.parametrize(
    ("code", "temporary"), [(socket.EAI_AGAIN, True), (socket.EAI_NONAME, False)]
)
def test_retry_only_temporary_dns_failures(monkeypatch, code, temporary):
    def unavailable(*args, **kwargs):
        raise socket.gaierror(code, "Ошибка разрешения имени")

    monkeypatch.setattr(socket, "getaddrinfo", unavailable)
    with pytest.raises(SourceAccessError) as error:
        public_ip("supplier.example", 443)
    assert error.value.temporary is temporary
