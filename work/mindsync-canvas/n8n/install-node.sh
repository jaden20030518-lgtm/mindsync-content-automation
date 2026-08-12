#!/bin/zsh
set -euo pipefail

N8N_ROOT="${0:A:h}"
NODE_VERSION="22.23.2"
ARCHIVE="node-v${NODE_VERSION}-darwin-arm64.tar.gz"
EXPECTED_SHA256="61130f394c1630d211dd50aecc4353d379480f36d3ac913cd85dbba1aed585c6"
RUNTIME_ROOT="${N8N_ROOT}/runtime"
NODE_HOME="${RUNTIME_ROOT}/node-v${NODE_VERSION}"

if [[ -x "${NODE_HOME}/bin/node" ]]; then
  "${NODE_HOME}/bin/node" --version
  exit 0
fi

mkdir -p "${RUNTIME_ROOT}"
TEMP_ROOT="$(mktemp -d)"
trap 'rm -rf "${TEMP_ROOT}"' EXIT

curl -fL --retry 3 "https://nodejs.org/dist/v${NODE_VERSION}/${ARCHIVE}" -o "${TEMP_ROOT}/${ARCHIVE}"
ACTUAL_SHA256="$(shasum -a 256 "${TEMP_ROOT}/${ARCHIVE}" | awk '{print $1}')"
if [[ "${ACTUAL_SHA256}" != "${EXPECTED_SHA256}" ]]; then
  print -u2 "Node.js checksum verification failed."
  exit 1
fi

tar -xzf "${TEMP_ROOT}/${ARCHIVE}" -C "${TEMP_ROOT}"
mv "${TEMP_ROOT}/node-v${NODE_VERSION}-darwin-arm64" "${NODE_HOME}"
ln -sfn "${NODE_HOME}" "${RUNTIME_ROOT}/current"
"${NODE_HOME}/bin/node" --version
