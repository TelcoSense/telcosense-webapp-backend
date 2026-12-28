#!/usr/bin/env bash
# Start both loopback servers from the two sibling checkouts.
set -eu
cd "$(dirname "$0")"
export PATH="$PWD/.venv/bin:$PATH"
frontend=../telcosense-webapp-frontend
if [[ ${1:-} == --check ]]; then
    exec .venv/bin/python dev.py "$@"
fi
if ! command -v bun >/dev/null || [[ ! -f $frontend/node_modules/vite/bin/vite.js ]]; then
    echo "Install Bun and follow the sibling frontend README first." >&2
    exit 1
fi

.venv/bin/python dev.py "$@" &
api=$!
(
    cd "$frontend"
    exec bun node_modules/vite/bin/vite.js --host 127.0.0.1 --port 3001 --strictPort
) &
ui=$!
cleanup() {
    kill "$ui" "$api" 2>/dev/null || true
    wait "$ui" "$api" 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 130' INT TERM
wait -n "$api" "$ui"
