#!/usr/bin/env bash
# scripts/compose.sh
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
compose=(docker compose --env-file .env.example)
if [[ -f .env ]]; then compose+=(--env-file .env); fi
compose+=(-f compose.yaml)
if [[ ${1:-} == --publish ]]; then
    compose+=(-f compose.publish.yaml)
    shift
fi
exec "${compose[@]}" "$@"
