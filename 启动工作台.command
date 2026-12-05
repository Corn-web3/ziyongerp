#!/bin/zsh
set -eu
cd -- "${0:A:h}"
if [[ ! -d frontend/node_modules && ! -f frontend/dist/index.html ]]; then
  npm --prefix frontend ci
fi
if [[ -d frontend/node_modules ]]; then
  npm --prefix frontend run build
fi
exec python3 -m backend.server "$@"
