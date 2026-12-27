#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
cargo fmt --all --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked
cargo build --locked
PYTHONOPTIMIZE=0 python3 tests/runtime.py "${CARGO_TARGET_DIR:-target}/debug/mymedia-subscriptions"

bash ci/measure.sh subscriptions
python3 ci/check_rust.py
