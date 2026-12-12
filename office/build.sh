#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$(readlink -f -- "${BASH_SOURCE[0]}")")"
tmp=$(mktemp .image-id.XXXXXXXX)
docker --host unix:///var/run/docker.sock build --iidfile "$tmp" -t outpost-office:v1 .
grep -Ex 'sha256:[0-9a-f]{64}' "$tmp"
mv -f "$tmp" .image-id
