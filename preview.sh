#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
export PATH="$PWD/node_modules/.bin:$PATH"
exec hugo server --bind 127.0.0.1 --port 8911 --baseURL http://localhost:8911/duke/ --disableFastRender "$@"
