#!/usr/bin/env bash
# Smoke-test the browser image with the production hardening: read-only root, tmpfs /tmp, all capabilities dropped,
# no-new-privileges, non-root. No network beyond the container's own loopback is used.
#   scripts/smoke-browser-image.sh [IMAGE]       (default localhost/crawler2-browser:dev)
set -euo pipefail
cd "$(dirname "$0")/.."
IMAGE=${1:-localhost/crawler2-browser:dev}
exec docker run --rm --init --read-only --tmpfs /tmp:size=512m --cap-drop ALL \
  --security-opt no-new-privileges:true --memory 1536m \
  -v "$PWD/scripts/smoke-browser-image.py:/smoke/smoke.py:ro" "$IMAGE" python /smoke/smoke.py
