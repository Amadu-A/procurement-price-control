#!/bin/sh
# scripts/listing-chromium.sh
# ChromeDriver удаляет собственный временный профиль вместе с сокетами и кешем браузера.
set -eu
for arg in "$@"; do
    case "$arg" in
        --user-data-dir=/tmp/*)
            profile=${arg#--user-data-dir=}
            if [ -d "$profile" ] && [ ! -L "$profile" ] && [ "$(dirname "$profile")" = /tmp ]; then
                export TMPDIR="$profile" XDG_CACHE_HOME="$profile/cache" XDG_CONFIG_HOME="$profile/config"
            fi
            ;;
    esac
done
exec /usr/bin/chromium "$@"
