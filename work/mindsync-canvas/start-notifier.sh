#!/bin/zsh
set -euo pipefail

CANVAS_ROOT="${0:A:h}"

export MINDSYNC_AUTO_IMPORT="false"
exec "${CANVAS_ROOT}/start-delivery.sh"
