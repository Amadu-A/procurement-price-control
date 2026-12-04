#!/usr/bin/env bash
# scripts/provision-rabbitmq.sh
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
broker=${1:?Укажите проверенное имя контейнера shared RabbitMQ}
user=procurement_price_control
vhost=procurement-price-control
if [[ $(docker inspect --format '{{ index .Config.Labels "com.docker.compose.service" }}' "$broker") != rabbitmq ]] ||
   [[ $(docker inspect --format '{{with index .NetworkSettings.Networks "ai-shared"}}yes{{end}}' "$broker") != yes ]]; then
    printf 'Контейнер не соответствует RabbitMQ в ai-shared.\n' >&2
    exit 1
fi
docker exec "$broker" rabbitmq-diagnostics -q ping
docker exec "$broker" rabbitmqctl help add_user >/dev/null

users=$(docker exec "$broker" rabbitmqctl list_users --silent)
vhosts=$(docker exec "$broker" rabbitmqctl list_vhosts --silent)
existing_user=$(awk -v user="$user" '$1 == user' <<< "$users")
existing_vhost=$(awk -v vhost="$vhost" '$1 == vhost' <<< "$vhosts")

if [[ -n $existing_user || -n $existing_vhost ]]; then
    if [[ -z $existing_user || -z $existing_vhost ]]; then
        printf 'Обнаружена только часть проектных ресурсов. Проверьте владельца.\n' >&2
        exit 1
    fi
    expected_user=$(printf '%s\t[]' "$user")
    permissions=$(docker exec "$broker" rabbitmqctl list_user_permissions "$user" --silent)
    vhost_permissions=$(docker exec "$broker" rabbitmqctl list_permissions -p "$vhost" --silent)
    expected_permissions=$(printf '%s\t.*\t.*\t.*' "$vhost")
    expected_vhost_permissions=$(printf '%s\t.*\t.*\t.*' "$user")
    if [[ $existing_user != "$expected_user" || $permissions != "$expected_permissions" ||
          $vhost_permissions != "$expected_vhost_permissions" ]]; then
        printf 'Существующие пользователь и vhost требуют проверки: права или теги отличаются.\n' >&2
        exit 1
    fi
    printf 'Проектные пользователь и vhost уже настроены.\n'
    exit 0
fi

password=$(python3 - <<'PY'
import pathlib
import re
import sys

path = pathlib.Path(".env")
if path.stat().st_mode & 0o077:
    sys.exit("Установите права 0600 на .env")
rows = path.read_text(encoding="utf-8").splitlines()
values = [line.partition("=")[2] for line in rows if line.startswith("RABBITMQ_PASSWORD=")]
if len(values) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{24,}", values[0]):
    sys.exit("Не удалось прочитать проектный RABBITMQ_PASSWORD")
print(values[0])
PY
)
docker exec "$broker" rabbitmqctl add_vhost "$vhost"
printf '%s\n' "$password" | docker exec -i "$broker" rabbitmqctl add_user "$user"
unset password
docker exec "$broker" rabbitmqctl set_permissions -p "$vhost" "$user" '.*' '.*' '.*'
docker exec "$broker" rabbitmqctl list_permissions -p "$vhost"
docker exec "$broker" rabbitmqctl list_user_permissions "$user"
