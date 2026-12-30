#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

# BuildBerth versions that retain top-level paths can keep this backend environment.
exec buildberth run --project llm-gateway-backend --profile uv-tests --keep .venv -- \
  sh -ec '
    export UV_PROJECT_ENVIRONMENT="$PWD/.venv"
    cd backend
    exec uv run --project . --locked --exact --no-active python -B -m pytest -p no:cacheprovider "$@"
  ' sh "$@"
