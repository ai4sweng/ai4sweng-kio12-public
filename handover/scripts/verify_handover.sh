#!/usr/bin/env bash
# Verify the handover package in a CLEAN Docker daemon (docker:29-dind, its own image store and networks),
# using only the files in handover/ - no repo, no host images, no GPU. Mock backend only (no model).
#
#   scripts/verify_handover.sh                       # stream the local image $TAG (default kio12-v3:handover) into the clean daemon
#   scripts/verify_handover.sh --archive FILE.tar.gz # load a gzipped docker-save archive instead (checks FILE.tar.gz.sha256)
#
# Steps: start dind -> docker load -> copy handover/ -> .env from .env.example (mock backend, test token, empty
# GGUF dir) -> check the compose file asks for the GPU and the external network -> create kio1-network ->
# compose up (GPU reservation removed: no GPU in dind; UC2 port published on 18012) -> health -> KIO1-style
# request checks (scripts/kio1_request_check.py) from a container on kio1-network -> UC2 port from the host side
# of the daemon -> restart and replay check -> tear everything down.
set -euo pipefail
HO="$(cd "$(dirname "$0")/.." && pwd)"
TAG="${TAG:-kio12-v3:handover}"; ARCHIVE=""
if [ "${1:-}" = "--archive" ]; then ARCHIVE="${2:?archive path}"; fi
DIND="kio12-handover-verify-$$"; VOL="$DIND-data"
OUTDIR="${VERIFY_OUT:-$HO/verify-output}"; mkdir -p "$OUTDIR"
cleanup() { docker rm -f "$DIND" >/dev/null 2>&1 || true; docker volume rm "$VOL" >/dev/null 2>&1 || true; }
trap cleanup EXIT
d() { docker exec "$DIND" "$@"; }
step() { echo; echo "== $*"; }

step "start clean Docker daemon ($DIND)"
docker run -d --privileged --name "$DIND" -e DOCKER_TLS_CERTDIR= -v "$VOL:/var/lib/docker" docker:29-dind >/dev/null
for i in $(seq 1 60); do d docker info >/dev/null 2>&1 && break; sleep 1; done
d docker info --format 'daemon {{.ServerVersion}}, images: {{.Images}}, containers: {{.Containers}}'

step "load image"
if [ -n "$ARCHIVE" ]; then
  if [ -f "$ARCHIVE.sha256" ]; then (cd "$(dirname "$ARCHIVE")" && sha256sum -c "$(basename "$ARCHIVE").sha256"); fi
  gunzip -c "$ARCHIVE" | docker exec -i "$DIND" docker load
else
  docker save "$TAG" | docker exec -i "$DIND" docker load
fi
TAG_LOADED="$(d docker images --format '{{.Repository}}:{{.Tag}}' | grep '^kio12-v3:' | head -1)"
echo "loaded: $TAG_LOADED"

step "copy handover files (only these)"
docker exec "$DIND" mkdir -p /handover
tar -C "$HO" --exclude=dist --exclude=verify-output --exclude=.env -cf - . | docker exec -i "$DIND" tar -C /handover -xf -
d ls /handover /handover/scripts
TOKEN="verify-$(head -c 12 /dev/urandom | od -An -tx1 | tr -d ' \n')"
d sh -c "mkdir -p /srv/gguf-empty && cd /handover && sed -e 's|^KIO12_IMAGE=.*|KIO12_IMAGE=$TAG_LOADED|' \
  -e 's|^KIO12_BACKEND=.*|KIO12_BACKEND=mock|' -e 's|^KIO12_GGUF_DIR=.*|KIO12_GGUF_DIR=/srv/gguf-empty|' \
  -e 's|^KIO12_GATEWAY_TOKEN=.*|KIO12_GATEWAY_TOKEN=$TOKEN|' -e 's|^KIO12_UC2_PORT=.*|KIO12_UC2_PORT=18012|' \
  .env.example > .env && chmod 600 .env"

step "compose config: GPU reservation, external network, no ports by default"
CFG="$(d sh -c 'cd /handover && docker compose config')"
echo "$CFG" | grep -q 'driver: nvidia' && echo "PASS GPU reservation present (driver nvidia)" || { echo "FAIL no GPU reservation"; exit 1; }
echo "$CFG" | grep -A3 '^networks:' | grep -q 'external: true' && echo "PASS external network" || { echo "FAIL network"; exit 1; }
echo "$CFG" | grep -q 'published:' && { echo "FAIL ports published by default"; exit 1; } || echo "PASS no host ports by default"
echo "$CFG" | grep -q 'read_only: true' && echo "PASS GGUF mount read-only" || { echo "FAIL GGUF mount not read-only"; exit 1; }

step "start (mock backend; GPU reservation removed because the clean daemon has no GPU)"
d sh -c 'cat > /tmp/no-gpu.yml <<Y
services:
  kio12:
    deploy: !reset {}
Y'
d docker network create kio1-network >/dev/null
COMPOSE="docker compose -f docker-compose.yml -f docker-compose.uc2-port.yml -f /tmp/no-gpu.yml"
d sh -c "cd /handover && $COMPOSE up -d --wait"
d docker ps --format '{{.Names}}  {{.Status}}  {{.Ports}}'

step "KIO1-style request checks (container on kio1-network, as KIO1 reaches http://kio12:8000/tasks)"
d docker run --rm --network kio1-network -v /handover/scripts/kio1_request_check.py:/check.py:ro -v /tmp:/out \
  --entrypoint python "$TAG_LOADED" /check.py --mode mock --uc2-token "$TOKEN" --save-example /out/example_s1.json
d cat /tmp/example_s1.json > "$OUTDIR/example_s1_mock.json"

step "UC2 port from the host side (127.0.0.1:18012 in the clean daemon)"
d sh -c "wget -qO- http://127.0.0.1:18012/health" && echo && echo "PASS UC2 /health on published port"
d sh -c "wget -qO- http://127.0.0.1:18012/tasks >/dev/null 2>&1" && { echo "FAIL /tasks reachable on UC2 port"; exit 1; } || echo "PASS /tasks not served on the UC2 port"

step "restart: idempotency store survives (same request replayed after restart)"
d sh -c "cd /handover && $COMPOSE restart && $COMPOSE up -d --wait" >/dev/null 2>&1
d docker run --rm --network kio1-network -v /tmp:/out --entrypoint python "$TAG_LOADED" -c "
import json, urllib.request
ex = json.load(open('/out/example_s1.json')); p = ex['request']
p['deadline_at'] = p['deadline_at'].replace(p['deadline_at'][:4], str(int(p['deadline_at'][:4]) + 1))
r = urllib.request.Request('http://kio12:8000/tasks', data=json.dumps(p).encode(),
    headers={'Content-Type': 'application/json', 'Idempotency-Key': p['idempotency_key']})
got = json.load(urllib.request.urlopen(r, timeout=30))
assert got == ex['reply'], 'reply differs after restart'
print('PASS stored reply replayed after container restart')"

step "logs contain IDs/status only (no task payload)"
LOGS="$(d docker logs kio12 2>&1)"
echo "$LOGS" | grep -q 'strcpy' && { echo "FAIL code found in logs"; exit 1; } || echo "PASS no code in kio12 logs"
echo "$LOGS" | grep 'KIO1 task finished' | tail -3

d sh -c "cd /handover && $COMPOSE down" >/dev/null 2>&1
echo; echo "ALL HANDOVER CHECKS PASSED (mock backend; example reply: $OUTDIR/example_s1_mock.json)"
