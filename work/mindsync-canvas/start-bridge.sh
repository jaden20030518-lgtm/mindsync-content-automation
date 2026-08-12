#!/bin/zsh
set -euo pipefail

CANVAS_ROOT="${0:A:h}"
WORKSPACE_ROOT="${CANVAS_ROOT:h:h}"
CLI_ROOT="${WORKSPACE_ROOT}/outputs/mindsync-cli"

export MINDSYNC_CANVAS_ROOT="${CANVAS_ROOT}"
export MINDSYNC_BRIDGE_PORT="8787"
export MINDSYNC_HEADLESS="${MINDSYNC_HEADLESS:-1}"

exec "${CLI_ROOT}/.venv/bin/mindsync-bridge"
