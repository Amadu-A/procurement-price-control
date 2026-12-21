# tests/test_petrovich_deploy.py
"""Проверки отложенного релиза без запуска Docker, Chromium и обращения к сайту."""

import asyncio
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from app.infrastructure.sources import petrovich_host as host
from scripts import check_petrovich_moscow as probe


@pytest.mark.parametrize("busy", (True, False))
async def test_probe_asks_only_for_idle_state(busy, monkeypatch):
    writer = Mock(wait_closed=AsyncMock())
    monkeypatch.setattr(
        asyncio, "open_unix_connection", AsyncMock(return_value=(Mock(), writer)), raising=False
    )
    request = AsyncMock(return_value={"ready": True, "busy": busy, "revision": "old"})
    monkeypatch.setattr(host.p.BrowserChannel, "request", request)
    if busy:
        with pytest.raises(SystemExit, match="занят"):
            await probe.ready("test", None, idle=True)
    else:
        await probe.ready("test", None, idle=True)
    request.assert_awaited_once_with(action="ready", version=host.p.VERSION)
    writer.close.assert_called_once()


@pytest.fixture
def stand(tmp_path, monkeypatch):
    if sys.platform != "linux" or not shutil.which("bash") or not shutil.which("flock"):
        pytest.skip("Для проверки блокировки службы нужны Linux, Bash и flock")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("up.sh", "petrovich-deploy.sh"):
        shutil.copyfile(Path("scripts") / name, scripts / name)
    sql = Path("app/infrastructure/database/petrovich_deploy.sql")
    (tmp_path / sql.parent).mkdir(parents=True)
    shutil.copyfile(sql, tmp_path / sql)
    (tmp_path / "examples").mkdir()
    (tmp_path / "examples/petrovich_reestr.json").touch()
    (tmp_path / ".runtime").mkdir()
    (tmp_path / ".runtime/enabled").write_text("old")
    monkeypatch.setattr(host, "RUNTIME", tmp_path / ".runtime/petrovich")
    # Подменяем только внешние команды. Настоящие up.sh, coproc и flock работают вместе.
    (scripts / "docker").write_text("#!/bin/sh\nexit 0\n")
    (scripts / "docker").chmod(0o700)
    (scripts / "petrovich-browser.sh").write_text(
        "petrovich_verify\necho new > .runtime/enabled\nexit 0\n"
    )
    (scripts / "compose.sh").write_text(
        r"""
echo "$*" >> calls
case "$*" in
    "ps -q postgres") echo test ;;
    "build procurement-api") if [[ -f race ]]; then touch busy; fi ;;
    "exec -T postgres "*)
        while IFS= read -r line; do
            case "$line" in
                '\echo guarded'|"SELECT 'guarded';")
                    if [[ -f busy ]]; then echo busy; else echo guarded; fi ;;
            esac
        done ;;
esac
"""
    )
    monkeypatch.setenv("PATH", str(scripts.resolve()) + os.pathsep + os.environ["PATH"])
    return tmp_path


def deploy(stand):
    return subprocess.run(
        ["bash", "scripts/up.sh", "--internal"],
        cwd=stand,
        capture_output=True,
        text=True,
        timeout=15,
        stdin=subprocess.DEVNULL,
    )


@pytest.mark.parametrize("condition", ("busy", "race"))
def test_account_for_job_queued_during_build(stand, condition):
    (stand / condition).touch()
    result = deploy(stand)
    assert result.returncode == 75 and "отложено" in result.stderr, result
    assert (stand / ".runtime/enabled").read_text() == "old"
    calls = (stand / "calls").read_text()
    assert "up -d --no-deps" not in calls
    assert ("build procurement-api" in calls) == (condition == "race")


async def test_busy_browser_defers_release_and_exception_releases_guard(stand):
    lock = asyncio.Lock()
    with pytest.raises(RuntimeError, match="авария"):
        async with host.session_guard(lock):
            result = await asyncio.to_thread(deploy, stand)
            assert result.returncode == 75 and "отложено" in result.stderr, result
            assert lock.locked() and (stand / ".runtime/enabled").read_text() == "old"
            raise RuntimeError("авария")
    result = await asyncio.to_thread(deploy, stand)
    assert result.returncode == 0, result
    assert (stand / ".runtime/enabled").read_text().strip() == "new"
    assert not lock.locked()
    async with host.session_guard(lock):
        assert lock.locked()


async def test_concurrent_session_cannot_open_during_deploy(stand):
    import fcntl

    lock = asyncio.Lock()
    with (stand / ".runtime/petrovich-deploy.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        with pytest.raises(host.p.Stop, match="обновление службы"):
            async with host.session_guard(lock):
                pytest.fail("Не должно быть обращения к поставщику")
    assert not lock.locked()


async def test_ready_reports_busy_while_blank_fails_without_launch(stand, monkeypatch):
    """Запросы по настоящему локальному сокету при занятом сеансе старой ревизии."""
    monkeypatch.setattr(host, "GENERATION", stand / ".runtime/enabled")
    monkeypatch.setattr(host.p, "registry", lambda: ({"sha256": "test"}, []))
    blank = AsyncMock()
    monkeypatch.setattr(host, "check_blank", blank)
    service = host.Service()

    async def request(action):
        client, server = socket.socketpair()
        reader, writer = await asyncio.open_unix_connection(sock=client)
        task = asyncio.create_task(service.handle(*await asyncio.open_unix_connection(sock=server)))
        try:
            channel = host.p.BrowserChannel(reader, writer, host.p.Network(1))
            async with asyncio.timeout(3):
                return await channel.request(action=action, version=host.p.VERSION)
        finally:
            writer.close()
            await writer.wait_closed()
            await task

    async with host.session_guard(service.lock):
        status = await request("ready")
        assert status["busy"] and status["revision"] == "old"
        with pytest.raises(host.p.Stop, match="во время обхода"):
            await request("blank")
        blank.assert_not_awaited()
    assert not (await request("blank"))["busy"]
    blank.assert_awaited_once()
