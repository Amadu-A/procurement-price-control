#!/usr/bin/env bash
# scripts/up.sh
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

internal=false
if [[ ${1:-} == --internal ]]; then
    internal=true
    shift
fi
if [[ $# -ne 0 ]]; then
    printf 'Использование: bash scripts/up.sh [--internal]\n' >&2
    exit 2
fi

compose=(bash scripts/compose.sh)
if ! "$internal"; then
    compose+=(--publish)
fi
"${compose[@]}" version >/dev/null
"${compose[@]}" config --quiet
docker network inspect ai-shared >/dev/null
api_id=$("${compose[@]}" ps -q procurement-api)
if "$internal" && [[ -n $api_id ]] && [[ -n $(docker port "$api_id") ]]; then
    printf 'Текущий API уже опубликован. Повторите запуск без --internal.\n' >&2
    exit 1
fi

if ! "$internal"; then
    readarray -t binding < <("${compose[@]}" config --format json | python3 -c '
import json, sys
ports = json.load(sys.stdin)["services"]["procurement-api"]["ports"][0]
print(ports.get("host_ip", "0.0.0.0"))
print(ports["published"])
')
    host=${binding[0]:?Не удалось прочитать IP публикации}
    port=${binding[1]:?Не удалось прочитать порт публикации}
    existing=
    if [[ -n $api_id ]]; then
        existing=$(docker port "$api_id" | awk -v addr="$host:$port" '$NF == addr {print $NF}')
    fi
    if [[ -z $existing ]]; then
        python3 - "$host" "$port" <<'PY'
import ipaddress
import socket
import sys
ip, port = sys.argv[1:]
family = socket.AF_INET6 if ipaddress.ip_address(ip).version == 6 else socket.AF_INET
with socket.socket(family) as sock:
    try:
        sock.bind((ip, int(port)))
    except OSError as exc:
        sys.exit(f"Публикация {ip}:{port} невозможна: {exc}")
PY
    fi
fi

guard=false
if [[ -f examples/petrovich_reestr.json || -e .runtime/enabled || -S .runtime/petrovich/browser.sock ]]; then
    guard=true
    source scripts/petrovich-deploy.sh
    if [[ -n $(bash scripts/compose.sh ps -q postgres) ]]; then
        # Не начинаем сборку при занятом импорте. На время самой сборки старт разрешён.
        petrovich_acquire
        petrovich_release
    fi
fi
"${compose[@]}" build procurement-api
if "$guard"; then
    # Не подменяем сервер БД с сеансом защиты. Даже если во время сборки начался
    # обход, до повторной проверки не меняем ни установку браузера, ни обработчик.
    "${compose[@]}" up -d --wait --no-recreate postgres
    petrovich_acquire
    if [[ -f examples/petrovich_reestr.json ]]; then
        (petrovich_parent_db=$PETROVICH_DB_PID; source scripts/petrovich-browser.sh install)
    fi
    petrovich_verify
else
    "${compose[@]}" up -d --wait postgres
fi
# Миграции выполняет штатный контейнер API перед открытием HTTP.
"${compose[@]}" up -d procurement-qdrant
"${compose[@]}" up -d --no-deps procurement-api
"${compose[@]}" exec -T procurement-api python -m app.cli broker
# HTTP открывается после миграций. Полная readiness дополнительно требует подписчика очереди.
"${compose[@]}" exec -T procurement-api python - <<'PY'
from time import monotonic, sleep
from urllib.error import URLError
from urllib.request import urlopen

from app.settings import Settings

url = f"http://127.0.0.1:{Settings().api_port}/health/live"
deadline = monotonic() + 600
while monotonic() < deadline:
    try:
        with urlopen(url, timeout=3) as response:
            if response.status == 200:
                break
    except (URLError, TimeoutError):
        sleep(2)
else:
    raise SystemExit("API не открыл HTTP после миграций")
PY
if "$guard"; then petrovich_verify; fi
"${compose[@]}" up -d --no-deps --wait procurement-api procurement-worker
if [[ -f examples/petrovich_reestr.json ]]; then
    "${compose[@]}" exec -T procurement-worker python - <<'PY'
import asyncio
from pathlib import Path
from app.infrastructure.sources import petrovich as p
from app.settings import Settings

async def verify():
    reader, writer = await asyncio.open_unix_connection(Settings().petrovich_socket)
    try:
        info = await p.BrowserChannel(reader, writer, p.Network(5)).request(action="blank",version=p.VERSION)
        if not (info["ready"] and info["registry"]==p.registry()[0]["sha256"]
                and info["revision"]==Path("BUILD_SHA").read_text().strip()):
            raise RuntimeError("Обработчик каталога не готов")
        print("Петрович · браузер готов, реестр и версия подтверждены")
    finally:
        writer.close()
        await writer.wait_closed()
asyncio.run(asyncio.wait_for(verify(), 50))
PY
fi
if "$guard"; then petrovich_release; fi
if ! "${compose[@]}" up -d --wait --wait-timeout 90 procurement-browser; then
    printf 'Chromium недоступен. Динамические публикации потребуют повторного обновления.\n' >&2
fi
if "$internal"; then
    printf 'API доступен внутри проекта. Для публикации укажите согласованный IP и порт.\n'
else
    printf 'Сервис: http://%s:%s/\n' "$host" "$port"
fi
"${compose[@]}" exec -T procurement-api python -m app.cli bootstrap
