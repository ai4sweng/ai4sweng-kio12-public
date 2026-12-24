#!/usr/bin/env bash
# Start Ollama (container-internal 127.0.0.1:11444, never published), create the v3 model from the
# read-only GGUF mount (kio12/model_setup.py), then serve :8000 (KIO1) and :8001 (UC2) from one process.
# If either process exits, the container exits and `restart: unless-stopped` restarts it.
set -euo pipefail
pids=()
term() { kill -TERM "${pids[@]}" 2>/dev/null || true; wait || true; exit 0; }
trap term TERM INT

if [ "${KIO12_BACKEND:-ollama}" = "ollama" ]; then
  python -m kio12.model_setup install   # model record + weights symlink, before Ollama reads its store
  ollama serve &
  pids+=($!)
  python -m kio12.model_setup check     # /api/show: GGUF digest, renderer/parser, Modelfile parameters
fi
python -m kio12.app &
pids+=($!)
set +e
wait -n "${pids[@]}"
code=$?
echo "[entrypoint] a process exited (code $code); stopping container" >&2
kill -TERM "${pids[@]}" 2>/dev/null
exit 1
