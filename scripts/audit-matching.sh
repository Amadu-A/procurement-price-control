#!/usr/bin/env bash
# scripts/audit-matching.sh
set -euo pipefail
umask 077
cd "$(dirname "${BASH_SOURCE[0]}")/.."
dest=.tmp/reports/product-matching-audit
mkdir -p .tmp/reports
if [[ -e "$dest" ]]; then
    echo "Каталог отчёта занят. Укажите свободное имя в AUDIT_OUTPUT для повторного прогона." >&2
fi
name=${AUDIT_OUTPUT:-product-matching-audit}
[[ "$name" =~ ^product-matching-audit(-[a-zA-Z0-9]+)?$ ]] || exit 2
dest=.tmp/reports/$name
mkdir -m 700 "$dest"
compose=(bash scripts/compose.sh)
container=$("${compose[@]}" ps -q procurement-api)
volume=$(docker inspect -f '{{range .Mounts}}{{if eq .Type "volume"}}{{.Name}}:{{.Destination}}{{end}}{{end}}' "$container")
[[ "$volume" == *_catalog_files:/* ]] || exit 2
git diff --exit-code HEAD -- app scripts/audit-matching.sh
# Одноразовый процесс с версией приложения из репозитория и томом документов только для чтения.
# Стандартный вывод передаёт только сформированные отчёты. Временная копия исчезает с процессом.
"${compose[@]}" run --rm --no-deps -T --pull never \
    -e AUDIT_SHA="$(git rev-parse HEAD)" -v "$volume:ro" -v "$PWD/app:/app/app:ro" \
    procurement-api sh -ec 'python -m app.infrastructure.database.matching_audit
        cd .tmp/reports/product-matching-audit
        tar -cf - REPORT.md summary.json same_supplier.csv false_merges.csv missed_merges.csv groups.csv controls.csv components.csv impact.csv' \
    | tar --no-same-owner -xf - -C "$dest"
test -s "$dest/summary.json"
echo "$dest/REPORT.md"
