#!/usr/bin/env bash
# scripts/init-env.sh
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
if [[ -f .env ]]; then
    printf 'Существующий .env сохранён.\n'
    exit 0
fi
umask 077
mkdir -p .tmp/temp
private_env=$(mktemp .tmp/temp/env.XXXXXXXX)
trap 'rm -f -- "$private_env"' EXIT
python3 - <<'PY' > "$private_env"
from base64 import urlsafe_b64encode
from secrets import token_bytes, token_urlsafe

for key in ("POSTGRES_PASSWORD", "RABBITMQ_PASSWORD", "OPERATOR_PASSWORD", "SESSION_SECRET", "ONEC_API_KEY"):
    print(f"{key}={token_urlsafe(36)}")
print("SUPPLIER_CREDENTIALS_KEY=" + urlsafe_b64encode(token_bytes(32)).decode("ascii"))
PY
ln -- "$private_env" .env
printf 'Создан .env с разрешениями 0600.\n'
