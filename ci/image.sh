#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

image="mymedia-subscriptions:ci-${GITHUB_RUN_ID:-$$}"
docker build -t "$image" .
export TOKEN
TOKEN=$(openssl rand -hex 24)
container=$(docker run --detach --rm --env TOKEN --env PREVIEW=1 \
  --publish 127.0.0.1::8879 "$image")
trap 'docker stop "$container" >/dev/null || true' EXIT
docker exec "$container" sh -ec '
  test "$(readlink /proc/1/exe)" = /usr/local/bin/mymedia-subscriptions
  ! command -v python3
  for i in 1 2 3 4 5; do subscriptions-healthcheck && break; sleep 1; done
  subscriptions-healthcheck
  command -v ffmpeg
  command -v ffprobe
  tesseract --list-langs | grep -x chi_sim
'
address=$(docker port "$container" 8879/tcp)
curl --fail --silent --show-error --retry 5 --retry-connrefused --max-time 8 \
  --header "Authorization: Bearer $TOKEN" --json '{"compact":true}' \
  "http://$address/api/state" | jq -e '.preview == true and .live == false and .shows == {}'
