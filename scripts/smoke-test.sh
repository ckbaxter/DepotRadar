#!/usr/bin/env bash
# Starttest für lokal gebaute Images: scripts/smoke-test.sh <backend-image> <web-image>
# Startet beide in einem eigenen Netz und fragt /api/ping direkt am Backend und über nginx ab.
set -euo pipefail

BACKEND_IMAGE=${1:?Aufruf: smoke-test.sh <backend-image> <web-image>}
WEB_IMAGE=${2:?Aufruf: smoke-test.sh <backend-image> <web-image>}
NET="smoke-$$"

cleanup() {
  docker rm -f "$NET-backend" "$NET-web" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker network create "$NET" >/dev/null
# Der Alias "backend" steht in proxy_pass der nginx-Konfiguration.
docker run -d --name "$NET-backend" --network "$NET" --network-alias backend "$BACKEND_IMAGE" >/dev/null
docker run -d --name "$NET-web" --network "$NET" --network-alias nginx "$WEB_IMAGE" >/dev/null

ping_backend() {
  docker exec "$NET-backend" python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/api/ping', timeout=4)"
}
ping_web() {
  docker exec "$NET-web" wget -q -O /dev/null http://127.0.0.1/api/ping
}

for _ in $(seq 1 30); do
  if ping_backend 2>/dev/null && ping_web 2>/dev/null; then
    echo "✓ Starttest bestanden"
    exit 0
  fi
  sleep 2
done

echo "✗ Starttest fehlgeschlagen: /api/ping antwortet nicht"
docker logs "$NET-backend" || true
docker logs "$NET-web" || true
exit 1
