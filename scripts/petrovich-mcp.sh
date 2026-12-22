#!/usr/bin/env bash
# scripts/petrovich-mcp.sh
# Установка из зафиксированного git-объекта и lock-файла, отдельно от worker и системного Python.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
umask 077
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
export TMPDIR="$PWD/.tmp/temp" UV_CACHE_DIR="$PWD/.tmp/uv" PYTHONPYCACHEPREFIX="$PWD/.tmp/pycache"
mkdir -p "$TMPDIR" "$UV_CACHE_DIR" "$PYTHONPYCACHEPREFIX" .runtime
rev=55c40c5015cb11eb28eacc0aa0ce422beea598a7
export UV_PROJECT_ENVIRONMENT="$PWD/.runtime/mcp-$rev"
python="$UV_PROJECT_ENVIRONMENT/bin/python"

if [[ ${1:-} == python ]]; then
    printf '%s\n' "$python"
    exit 0
fi
[[ ${1:-} == install ]] || exit 2
printf '%s  %s\n' \
   24768d3628534b47574b567b2c08b74ccf8ee00a13c60bc1ad5937a47e609467 "$HOME/chrome-for-testing/chrome-linux64/chrome" \
   7d623d855628ce7b83b23cd1e9274ae29ab8033fb02dfeaf5a55e60f101d88e1 /opt/google/chrome/chrome-sandbox | sha256sum --check
if [[ ! -e "$UV_PROJECT_ENVIRONMENT/.ready" ]]; then
    cache="$PWD/.tmp/petrovich-upstream.git"
    if [[ ! -d "$cache" ]]; then git init -q --bare "$cache"; fi
    if ! git -C "$cache" cat-file -e "$rev^{commit}" 2>/dev/null; then
        GIT_TERMINAL_PROMPT=0 timeout 90 git -C "$cache" fetch --no-tags --depth=1 \
            https://github.com/Vladimir-Human/ru-marketplace-mcp.git "$rev"
    fi
    work=$(mktemp -d "$TMPDIR/petrovich-mcp.XXXXXXXX")
    git -C "$cache" archive "$rev" | tar -xf - -C "$work"
    (
        cd "$work"
        echo '72d45597c7138e53c1c37d5683fdf46482978bb5c87e1284872091dc2e5be60d  uv.lock' | sha256sum --check
        uv sync --frozen --no-dev --no-editable --package petrovich-connector --python 3.12.15
        # В рабочем опыте CDP установлен отдельно от базовых зависимостей коннектора.
        uv pip install --python "$python" --no-deps playwright==1.66.1 greenlet==3.5.6 websockets==17.4
    )
fi
uv pip check --python "$python"
"$python" -B - <<'PY'
from importlib.metadata import version
import sys
pins = {'petrovich-connector':'3.0.1','mcp-core':'3.0.1','playwright':'1.66.1',
        'fastmcp':'4.2.6','mcp':'2.3.0','pydantic':'2.14.4','httpx':'0.29.0',
        'websockets':'17.4','greenlet':'3.5.6','pydantic-settings':'2.16.3'}
if sys.version_info[:3] != (3,12,15) or any(version(k)!=v for k,v in pins.items()):
    sys.exit("Изменились зависимости MCP")
PY
printf '%s\n' "$rev" > "$UV_PROJECT_ENVIRONMENT/.ready"
