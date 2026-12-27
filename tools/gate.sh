#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

if [[ -d ".venv/bin" ]]; then
  export PATH="$PWD/.venv/bin:$PATH"
fi

echo "==> ruff check"
ruff check src tests tools

echo "==> ruff format --check"
ruff format --check src tests tools

echo "==> mypy"
mypy src

echo "==> check_arch"
python tools/check_arch.py

echo "==> pytest"
pytest -q
