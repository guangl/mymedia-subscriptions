#!/usr/bin/env bash
# Exercise the instrumented service through the same Rust client as the real executable.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p coverage
if ! mkdir coverage/measure.lock.d; then
  echo "Another LLVM measurement is using coverage/measure.lock.d" >&2
  exit 1
fi
trap 'rmdir coverage/measure.lock.d' EXIT
unset MYMEDIA_TEST_MEDIA MYMEDIA_TEST_RESULT MYMEDIA_TEST_GATEWAY MYMEDIA_TEST_RUNTIME MYMEDIA_TEST_INSTRUMENTED_BIN

executable() {
  jq -ers --arg name "$1" '
    [.[] | select(.reason == "compiler-artifact" and .profile.test and .target.name == $name and .executable) | .executable]
    | unique | if length == 1 then .[0] else error("expected one test executable for " + $name) end
  ' "$2"
}

cargo test --locked --test runtime --no-run --message-format=json-render-diagnostics >coverage/client.targets
client=$(executable runtime coverage/client.targets)
toolchain=nightly-2026-12-20
export RUSTC="$(rustup which --toolchain "$toolchain" rustc)"
export RUSTDOC="$(rustup which --toolchain "$toolchain" rustdoc)"
export PATH="$(dirname "$RUSTC"):$PATH"
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$PWD/target}/instrumented"
variables=$(cargo llvm-cov show-env --branch --sh)
eval "$variables"
cargo llvm-cov clean --workspace
cargo test --locked --lib --example cutover --no-run \
  --message-format=json-render-diagnostics >coverage/service.targets
service=$(executable mymedia_subscriptions coverage/service.targets)
cutover=$(executable cutover coverage/service.targets)
"$service" | tee coverage/service.log
"$cutover" | tee coverage/cutover.log
MYMEDIA_TEST_INSTRUMENTED_BIN="$service" "$client" | tee coverage/instrumented.log

# Cover the executable adapter as well as the shared library.
cargo rustc --locked --bin mymedia-subscriptions -- --emit=obj="$PWD/coverage/adapter.o"
adapter="$CARGO_TARGET_DIR/debug/mymedia-subscriptions"
fixture=$(mktemp -d "$PWD/coverage/adapter.XXXXXX")
printf '[[],{}]' | STATE="$fixture/state.json" "$adapter" preview
rm -f "$fixture/state.json" "$fixture/state.lock"
rmdir "$fixture"
llvm="$("$RUSTC" --print sysroot)/lib/rustlib/$("$RUSTC" -vV | awk '/^host:/ {print $2}')/bin"
"$llvm/llvm-profdata" merge -sparse "$CARGO_TARGET_DIR"/*.profraw -o coverage/subscriptions.profdata
for format in text lcov; do
  extension=json
  if [[ "$format" == lcov ]]; then extension=lcov; fi
  "$llvm/llvm-cov" export -format="$format" -instr-profile=coverage/subscriptions.profdata \
    -ignore-filename-regex='/tests/' "$service" -object "$cutover" -object "$PWD/coverage/adapter.o" "$PWD/src" "$PWD/examples" > "coverage/subscriptions.$extension"
done
