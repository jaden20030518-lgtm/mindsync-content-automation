#!/bin/zsh
set -euo pipefail

CANVAS_ROOT="${0:A:h}"
mkdir -p "${CANVAS_ROOT}/state"
"${CANVAS_ROOT}/start-bridge.sh" >"${CANVAS_ROOT}/state/bridge.log" 2>&1 &
BRIDGE_PID=$!
"${CANVAS_ROOT}/start-delivery.sh" >"${CANVAS_ROOT}/state/delivery.log" 2>&1 &
DELIVERY_PID=$!
"${CANVAS_ROOT}/n8n/start-n8n.sh" &
N8N_PID=$!

cleanup() {
  kill "${BRIDGE_PID}" "${DELIVERY_PID}" "${N8N_PID}" 2>/dev/null || true
  wait "${BRIDGE_PID}" "${DELIVERY_PID}" "${N8N_PID}" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

wait "${N8N_PID}"
