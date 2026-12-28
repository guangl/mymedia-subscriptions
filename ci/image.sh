#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

export MYMEDIA_TEST_IMAGE="mymedia-subscriptions:ci-${GITHUB_RUN_ID:-$$}"
docker build --build-context organizer=../organizer -t "$MYMEDIA_TEST_IMAGE" .
cargo test --locked --test image -- --include-ignored
