#!/bin/zsh
set -euo pipefail

N8N_ROOT="${0:A:h}"
CANVAS_ROOT="${N8N_ROOT:h}"
NODE_BIN="${N8N_ROOT}/runtime/current/bin"

if [[ ! -x "${NODE_BIN}/node" ]]; then
  print -u2 "Run ./install-node.sh and ./install-n8n.sh before starting n8n."
  exit 1
fi

export PATH="${NODE_BIN}:${PATH}"
export N8N_HOST="127.0.0.1"
export N8N_LISTEN_ADDRESS="127.0.0.1"
export N8N_PORT="5678"
export N8N_PROTOCOL="http"
export N8N_USER_FOLDER="${CANVAS_ROOT}/state/n8n"
export N8N_DIAGNOSTICS_ENABLED="false"
export N8N_PERSONALIZATION_ENABLED="false"
export N8N_TEMPLATES_ENABLED="false"
export N8N_UNVERIFIED_PACKAGES_ENABLED="false"
export N8N_RUNNERS_TASK_TIMEOUT="300"
export N8N_SECURE_COOKIE="false"

mkdir -p "${N8N_USER_FOLDER}"
exec "${N8N_ROOT}/node_modules/.bin/n8n" start
