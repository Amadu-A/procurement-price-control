#!/usr/bin/env bash
# scripts/test.sh
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
mkdir -p .tmp/{temp,logs,reports,pytest_cache,ruff_cache,pycache,coverage,uv,browser}
export UV_CACHE_DIR="$PWD/.tmp/uv" UV_PROJECT_ENVIRONMENT="$PWD/.tmp/venv-312"
export RUFF_CACHE_DIR="$PWD/.tmp/ruff_cache" PYTHONPYCACHEPREFIX="$PWD/.tmp/pycache"
export COVERAGE_FILE="$PWD/.tmp/coverage/.coverage" TMPDIR="$PWD/.tmp/temp"
if command -v uv >/dev/null; then
    uv sync --locked --no-install-project --python 3.12
    uv run --no-sync ruff check app migrations tests
    uv run --no-sync ruff format --check app migrations tests
    uv run --no-sync python -m pytest --basetemp .tmp/temp/pytest
else
    docker build -t procurement-price-control:quality .
    docker run --rm --user "$(id -u):$(id -g)" \
        -e UV_CACHE_DIR=/app/.tmp/uv -e UV_PROJECT_ENVIRONMENT=/app/.tmp/venv-312-docker \
        -e RUFF_CACHE_DIR=/app/.tmp/ruff_cache -e UV_PYTHON_INSTALL_DIR=/app/.tmp/python \
        -v "$PWD/tests:/app/tests:ro" -v "$PWD/scripts:/app/scripts:ro" -v "$PWD/.tmp:/app/.tmp" \
        procurement-price-control:quality sh -ec '
            uv sync --locked --no-install-project --python 3.12
            uv run --no-sync ruff check app migrations tests
            uv run --no-sync ruff format --check app migrations tests
            uv run --no-sync python -m pytest --basetemp .tmp/temp/pytest
        '
fi
if command -v node >/dev/null; then
    while IFS= read -r -d '' path; do
        node --input-type=module --check < "$path"
    done < <(find app/presentation/static -name '*.js' -print0)
fi
git diff --check
