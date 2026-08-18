#!/bin/zsh
set -euo pipefail

CANVAS_ROOT="${0:A:h}"
WORKSPACE_ROOT="${CANVAS_ROOT:h:h}"
CLI_ROOT="${WORKSPACE_ROOT}/outputs/mindsync-cli"

if [[ -f "${CANVAS_ROOT}/.env" ]]; then
  set -a
  source "${CANVAS_ROOT}/.env"
  set +a
fi

export MINDSYNC_CANVAS_ROOT="${CANVAS_ROOT}"
export MINDSYNC_BRIDGE_PORT="8787"
# Keep local reference-media resolution stable when launched by n8n or
# LaunchServices with a different HOME than the interactive shell.
export MINDSYNC_DOWNLOAD_ROOT="${MINDSYNC_DOWNLOAD_ROOT:-${HOME}/Downloads}"
export MINDSYNC_HEADLESS="${MINDSYNC_HEADLESS:-1}"
export MINDSYNC_POLL_INITIAL_SECONDS="${MINDSYNC_POLL_INITIAL_SECONDS:-2}"
export MINDSYNC_POLL_SECONDS="${MINDSYNC_POLL_SECONDS:-8}"
export MINDSYNC_BATCH_IDENTITY_TIMEOUT_SECONDS="${MINDSYNC_BATCH_IDENTITY_TIMEOUT_SECONDS:-15}"
export MINDSYNC_COMPILE_CONCURRENCY="${MINDSYNC_COMPILE_CONCURRENCY:-4}"
export MINDSYNC_PROMPT_RUNNER="${MINDSYNC_PROMPT_RUNNER:-codex}"
export MINDSYNC_REFERENCE_ASSET_ROOT="${MINDSYNC_REFERENCE_ASSET_ROOT:-/Users/jgpy/Documents/Codex/2026-08-13/cn/outputs/IP资产包}"

exec "${CLI_ROOT}/.venv/bin/mindsync-bridge"
