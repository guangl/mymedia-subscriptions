#!/bin/zsh
cd "$(dirname "$0")" || exit 1
if ! curl -fsS http://127.0.0.1:18879/healthz >/dev/null 2>&1; then
  demo/run.sh &
  pid=$!
  sleep 2
fi
open http://127.0.0.1:18879/subscriptions
if [[ -n "$pid" ]]; then wait "$pid"; fi
