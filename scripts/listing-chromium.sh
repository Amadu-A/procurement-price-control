#!/bin/bash
# scripts/listing-chromium.sh
# Только сеанс обхода просит поместить временные файлы в одноразовый профиль ChromeDriver.
set -euo pipefail
args=()
profile=
listing=false
for arg in "$@"; do
    case "$arg" in
        --ppc-listing) listing=true; continue ;;
        --user-data-dir=/tmp/*) profile=${arg#--user-data-dir=} ;;
    esac
    args+=("$arg")
done
if [[ $listing = true ]]; then
    [[ -d "$profile" && ! -L "$profile" && "$(dirname "$profile")" = /tmp ]]
    export TMPDIR="$profile" XDG_CACHE_HOME="$profile/cache" XDG_CONFIG_HOME="$profile/config"
fi
exec /usr/bin/chromium "${args[@]}"
