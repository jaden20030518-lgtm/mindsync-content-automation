#!/bin/zsh
set -euo pipefail

N8N_ROOT="${0:A:h}"
NODE_BIN="${N8N_ROOT}/runtime/current/bin"
if [[ ! -x "${NODE_BIN}/node" ]]; then
  print -u2 "Run ./install-node.sh before installing n8n."
  exit 1
fi

export PATH="${NODE_BIN}:${PATH}"
export NPM_CONFIG_CACHE="${N8N_ROOT}/../state/npm-cache"
mkdir -p "${NPM_CONFIG_CACHE}"
cd "${N8N_ROOT}"
npm install --omit=dev --legacy-peer-deps --no-audit --no-fund
./node_modules/.bin/n8n --version
