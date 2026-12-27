#!/bin/sh
set -eu
printf 'Authorization: Bearer %s\n' "$TOKEN" |
    curl --noproxy '*' -fsS --max-time 6 --header @- --json '{"compact":true}' \
        -o /dev/null http://127.0.0.1:8879/api/state
