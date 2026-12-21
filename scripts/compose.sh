#!/usr/bin/env bash
# scripts/compose.sh
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
# Метка исходников попадает в образ API и выдаваемый им комплект.
PPC_BUILD_SHA=$(git rev-parse --verify HEAD 2>/dev/null || echo unversioned)
export PPC_BUILD_SHA
compose=(docker compose --env-file .env.example)
if [[ -f .env ]]; then compose+=(--env-file .env); fi
compose+=(-f compose.yaml)
if [[ ${1:-} == --publish ]]; then
    compose+=(-f compose.publish.yaml)
    shift
fi
if [[ ${1:-} == --audit ]]; then compose+=(-f compose.audit.yaml); shift; fi
exec "${compose[@]}" "$@"
