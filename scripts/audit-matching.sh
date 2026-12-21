#!/usr/bin/env bash
# scripts/audit-matching.sh
set -euo pipefail
umask 077
cd "$(dirname "${BASH_SOURCE[0]}")/.."
mkdir -p .tmp/reports
name=${AUDIT_OUTPUT:-product-matching-audit}
[[ "$name" =~ ^product-matching-audit(-[a-zA-Z0-9]+)?$ ]] || exit 2
dest=.tmp/reports/$name
if [[ -e "$dest" ]]; then
    [[ -d "$dest" && -O "$dest" && ! -L "$dest" && -z "$(ls -A "$dest")" ]] || {
        echo "Каталог отчёта занят. Укажите свободное имя в AUDIT_OUTPUT." >&2
        exit 2
    }
else
    mkdir -m 700 "$dest"
fi
[[ "$(stat -c %a "$dest")" == 700 ]] || exit 2
exec 8<"$dest"
flock -n 8
compose=(bash scripts/compose.sh --audit)
git diff --exit-code HEAD -- app scripts/audit-matching.sh
# Одноразовый процесс с версией приложения из репозитория и томом документов только для чтения.
# Стандартный вывод передаёт только сформированные отчёты. Временная копия исчезает с процессом.
git archive --format=tar HEAD app | "${compose[@]}" run --rm --no-deps -T --pull never \
    -e AUDIT_SHA="$(git rev-parse HEAD)" \
    procurement-api sh -ec 'tar --no-same-owner -xf -
        test -d "$DATA_DIR/specifications"
        grep -q " $DATA_DIR [^ ]* ro," /proc/mounts
        python -m app.infrastructure.database.matching_audit
        cd .tmp/reports/product-matching-audit
        tar -cf - REPORT.md summary.json same_supplier.csv false_merges.csv missed_merges.csv groups.csv controls.csv components.csv impact.csv' \
    | tar --no-same-owner -xf - -C "$dest"
test -s "$dest/summary.json"
python3 -B -m app.infrastructure.database.matching_audit.verify "$dest" "$(git rev-parse HEAD)"
echo "$dest/REPORT.md"
