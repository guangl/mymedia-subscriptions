#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p coverage
export COVERAGE_FILE="$PWD/coverage/data"
rm -f coverage/{tests.xml,coverage.json}
uv run --frozen python -m coverage run --branch --source=subscriptions -m pytest -q --junitxml=coverage/tests.xml
uv run --frozen python -m coverage json -o coverage/coverage.json
uv run --frozen python ci/check_coverage.py
