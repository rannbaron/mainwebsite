#!/usr/bin/env bash
# Build locally, then push Hugo source; GitHub publishes /duke/ automatically.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

if (( $# > 1 )); then
  echo "Usage: $0 [commit message]" >&2
  exit 2
fi

expected_remote='git@github.com:rannbaron/mainwebsite.git'
if [[ "$(git branch --show-current)" != 'duke-source' ]] ||
   [[ "$(git remote get-url --push origin)" != "$expected_remote" ]] ||
   [[ "$(git rev-parse --abbrev-ref --symbolic-full-name '@{upstream}')" != 'origin/duke-source' ]]; then
  echo 'Refusing to publish: expected origin/duke-source in rannbaron/mainwebsite.' >&2
  exit 1
fi

if [[ ! -x node_modules/.bin/tailwindcss ]]; then
  npm ci --no-audit --no-fund
fi

echo '==> [1/3] Building the Duke website...'
npm run build

echo '==> [2/3] Committing source changes...'
git add --all
if ! git diff --cached --quiet; then
  git commit -m "${1:-Update Duke website ($(date +%F))}"
else
  echo 'No source changes to commit.'
fi

echo '==> [3/3] Pushing source to GitHub...'
git push origin HEAD:duke-source
printf '\nSource pushed. GitHub Actions builds and publishes https://rannbar-on.com/duke/\n'
printf 'Progress: https://github.com/rannbaron/mainwebsite/actions\n'
