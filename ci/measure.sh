#!/usr/bin/env bash
# Collect the same LLVM data for an individual debugging session or a complete gate.
set -euo pipefail
cd "$(dirname "$0")/.."
name=${1:-subscriptions}
[[ $name =~ ^[a-zA-Z0-9_-]+$ ]] || exit 2
mkdir -p coverage
if [[ ${2:-} != --locked ]]; then
  exec python3 -c 'import fcntl,subprocess,sys
with open("coverage/measure.lock","w") as lock:
    fcntl.flock(lock,fcntl.LOCK_EX)
    sys.exit(subprocess.call(["bash","ci/measure.sh",sys.argv[1],"--locked"]))' "$name"
fi
toolchain=nightly-2026-12-20
export RUSTC="$(rustup which --toolchain "$toolchain" rustc)"
export RUSTDOC="$(rustup which --toolchain "$toolchain" rustdoc)"
export PATH="$(dirname "$RUSTC"):$PATH"
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$PWD/target}/instrumented"
export MYMEDIA_TEST_DVD="$PWD/coverage/synthetic.iso"
uv run --frozen python -c 'import os,sys,pathlib; sys.path.insert(0,"tests"); from test_video_dvd import image; pathlib.Path(os.environ["MYMEDIA_TEST_DVD"]).write_bytes(image())'
variables=$(cargo llvm-cov show-env --branch --sh)
eval "$variables"
cargo llvm-cov clean --workspace
cargo test --locked --no-run --message-format=json-render-diagnostics >"coverage/$name.targets"
exe=$(jq -rs '[.[]|select(.reason=="compiler-artifact" and .profile.test and .executable)|.executable]|unique|if length==1 then .[0] else error("no test binary") end' "coverage/$name.targets")
failure=0
"$exe" >"coverage/$name.log" || { tail -50 "coverage/$name.log"; failure=1; }
tail -2 "coverage/$name.log"
MYMEDIA_TEST_RUNTIME=1 PYTHONOPTIMIZE=0 python3 tests/runtime.py "$exe" >>"coverage/$name.log" || failure=1
cargo llvm-cov report --json --output-path "coverage/$name.json" --ignore-filename-regex '/tests\.rs$'
cargo llvm-cov report --lcov --output-path "coverage/$name.lcov" --ignore-filename-regex '/tests\.rs$'
python3 ci/gaps.py "$name"
exit "$failure"
