#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
bash ci/rust.sh

# Preserve the reference suite during the migration.
export MYMEDIA_TEST_SUBSCRIPTIONS_BIN="${CARGO_TARGET_DIR:-$PWD/target}/debug/mymedia-subscriptions"
uv run --frozen python tests/compatibility.py "$MYMEDIA_TEST_SUBSCRIPTIONS_BIN"
mkdir -p coverage
export COVERAGE_FILE="$PWD/coverage/data"
rm -f coverage/{tests.xml,coverage.json}
uv run --frozen python -m coverage run --branch --source=subscriptions -m pytest -q --junitxml=coverage/tests.xml
uv run --frozen python -m coverage json -o coverage/coverage.json
uv run --frozen python ci/check_coverage.py
