#!/bin/sh
# Live regression for the Assistant against the running demo environment:
#   compose project lumen-assistant (API on localhost:8100) and Vite on localhost:5173
#   started with VITE_MOCK=true VITE_ASSISTANT_MOCK=false VITE_ASSISTANT_BASE_URL=http://localhost:8100.
# Synthetic data only. Usage, from assistant-service/:  sh scripts/live/run.sh [out-dir]
# The API sections restart and kill services; the restricted check revokes and restores
# synthetic-user-1's access to batch-0420. Screenshots go to out-dir (default: ./live-out).
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
OUT=$(mkdir -p "${1:-live-out}" && cd "${1:-live-out}" && pwd)
chmod 777 "$OUT"
PSQL="docker compose -p lumen-assistant exec -T db psql -U postgres -d lumen -Atqc"
ui() {
  docker run --rm --network host --ipc=host -v "$HERE":/ui:ro -v "$OUT":/out -w /ui \
    mcr.microsoft.com/playwright/python:v1.49.1-jammy \
    sh -c "pip install -q playwright==1.49.1 2>/dev/null; python $*"
}

python3 "$HERE/api_check.py"
ui ui_demo.py
ui ui_scroll.py
ui ui_visual.py main
ui ui_existing.py

(cd "$HERE" && python3 -c 'import ui_common as u; u.seeded([("graph", "Plot mean latency by iteration", ["batch-0420"])])')
$PSQL "DELETE FROM synthetic_auth.batch_access WHERE user_id = 'synthetic-user-1' AND batch_id = 'batch-0420'"
trap '$PSQL "INSERT INTO synthetic_auth.batch_access (user_id, batch_id) VALUES ('"'"'synthetic-user-1'"'"', '"'"'batch-0420'"'"') ON CONFLICT DO NOTHING"' EXIT
ui ui_visual.py restricted
