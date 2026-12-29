#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT/apps/backend"

if [ ! -d ".venv" ]; then
  echo "[demo] Installing Python backend dependencies via uv..."
  uv sync --locked
fi

if [ ! -d "$REPO_ROOT/node_modules" ]; then
  echo "[demo] Installing frontend dependencies via npm..."
  (cd "$REPO_ROOT" && npm install)
fi

exec uv run --frozen python "$REPO_ROOT/scripts/demo_sandbox.py" "$@"
