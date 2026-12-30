#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
cargo fmt --all --check
cargo clippy --locked --workspace --all-targets -- -D warnings
cargo test --locked --workspace
cargo test --locked --profile fixtures --features peer-only --test peer_only
cargo build --locked --profile fixtures --bin mymedia-discovery --features fixtures
python3 tests/discovery.py "${CARGO_TARGET_DIR:-$PWD/target}/fixtures/mymedia-discovery"
