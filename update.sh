#!/usr/bin/env bash
# This migration copy builds locally only. Publishing is intentionally deferred.
set -euo pipefail
cd "$(dirname "$0")"
exec bash build-local.sh "$@"
