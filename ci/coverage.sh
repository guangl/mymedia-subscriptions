#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
cargo fmt --all --check
cargo clippy --locked --workspace --all-targets -- -D warnings
cargo test --locked --workspace
cargo build --locked --bin mymedia-discovery --features fixtures
python3 tests/discovery.py "${CARGO_TARGET_DIR:-$PWD/target}/debug/mymedia-discovery"
