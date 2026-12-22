#!/usr/bin/env bash
# scripts/petrovich-browser.sh
# Локальная служба каталогов. Не читает .env, не публикует сетевые порты.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
export PATH="$HOME/.local/bin:/snap/bin:/usr/local/bin:/usr/bin:/bin"
state="$PWD/.runtime"
run="$state/petrovich"
py=$(bash scripts/petrovich-mcp.sh python)
export PYTHONPYCACHEPREFIX="$PWD/.tmp/pycache" TMPDIR="$PWD/.tmp/temp" UV_CACHE_DIR="$PWD/.tmp/uv"
export PETROVICH_CACHE_TTL=0 PETROVICH_CITY_CODE=msk PETROVICH_MIN_GAP=2 PETROVICH_SESSION_WAIT_S=25
export PETROVICH_MAX_BODY_BYTES=4000000 PETROVICH_TIMEOUT=35
ulimit -c 0
umask 077
if [[ $1 == install || $1 == remove ]]; then
    if [[ -z ${petrovich_parent_db:-} ]]; then
        source scripts/petrovich-deploy.sh
        petrovich_acquire
    fi
    petrovich_verify
fi
mkdir -p "$run" "$TMPDIR" "$UV_CACHE_DIR" "$PWD/.tmp/logs"
chmod 0711 "$run"
unset HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy

if [[ $1 == serve ]]; then
    [[ -e "$state/enabled" ]] || exit 0
    exec flock -n -E 0 "$state/browser.lock" xvfb-run -a -s '-screen 0 1440x900x24 -nolisten tcp' \
        "$py" -m app.infrastructure.sources.petrovich_host
fi
if [[ $1 == ready ]]; then
    exec "$py" -m scripts.check_petrovich_moscow
fi
[[ "$1" == install || "$1" == remove ]] || exit 2
if [[ "$1" == install ]]; then
    test -s examples/petrovich_reestr.json
    for cmd in uv crontab flock git sha256sum xvfb-run xauth; do
        command -v "$cmd" >/dev/null || { echo "Для Петровича требуется $cmd"; exit 1; }
    done
    systemctl is-active --quiet cron
    bash scripts/petrovich-mcp.sh install
fi
# Обновляем только строку своего каталога, с проверкой исходного crontab.
petrovich_verify
python3 - "$1" <<'PY'
import os, pathlib, shlex, subprocess, sys
root=pathlib.Path.cwd()
if any(c in str(root) for c in "%\n\r"):
    sys.exit("Недопустимый путь проекта для cron")
marker="# procurement-price-control:petrovich"
line="* * * * * cd "+shlex.quote(str(root))+" && mkdir -p .tmp/logs && /bin/bash scripts/petrovich-browser.sh serve >>.tmp/logs/petrovich-service.log 2>&1 "+marker
env=dict(os.environ,LC_ALL="C")
def current():
    proc=subprocess.run(["crontab","-l"],env=env,capture_output=True,text=True)
    if proc.returncode and not (proc.returncode==1 and proc.stderr.startswith("no crontab for ")):
        sys.exit("Ошибка чтения пользовательского crontab")
    return proc.stdout
old=current()
if any(s.endswith(marker) and s!=line for s in old.splitlines()):
    sys.exit("Уже зарегистрирована служба из другого каталога")
new="".join(s for s in old.splitlines(keepends=True) if s.rstrip("\n")!=line)
if sys.argv[1]=="install":
    new+=("\n" if new and not new.endswith("\n") else "")+line+"\n"
if new!=old:
    if current()!=old:
        sys.exit("Изменился crontab, повторите после сверки")
    subprocess.run(["crontab","-"],input=new,env=env,text=True,check=True)
PY
petrovich_verify
if [[ $1 == remove ]]; then
    unlink "$state/enabled" 2>/dev/null || test ! -f "$state/enabled"
    exit 0
fi
git rev-parse HEAD > "$state/enabled.new"
mv -f "$state/enabled.new" "$state/enabled"
# Проверяем реальный запуск из cron без процесса, привязанного к SSH.
for i in {1..100}; do
    if [[ -S "$run/browser.sock" ]] && "$py" -m scripts.check_petrovich_moscow --revision "$(cat "$state/enabled")" 2>/dev/null; then
        exit 0
    fi
    sleep 1
done
echo 'Браузер Петровича не подтвердил готовность. См. .tmp/logs/petrovich-service.log' >&2
exit 1
