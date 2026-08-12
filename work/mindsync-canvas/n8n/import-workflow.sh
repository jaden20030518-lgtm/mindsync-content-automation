#!/bin/zsh
set -euo pipefail

N8N_ROOT="${0:A:h}"
CANVAS_ROOT="${N8N_ROOT:h}"
NODE_BIN="${N8N_ROOT}/runtime/current/bin"

export PATH="${NODE_BIN}:${PATH}"
export N8N_USER_FOLDER="${CANVAS_ROOT}/state/n8n"
export N8N_DIAGNOSTICS_ENABLED="false"
export N8N_PERSONALIZATION_ENABLED="false"
export N8N_TEMPLATES_ENABLED="false"
export N8N_UNVERIFIED_PACKAGES_ENABLED="false"

"${N8N_ROOT}/node_modules/.bin/n8n" import:workflow \
  --input="${N8N_ROOT}/workflows/mindsync-local-canvas.json"

exec "${N8N_ROOT}/node_modules/.bin/n8n" publish:workflow \
  --id="mindsync-local-canvas"
