#!/bin/zsh
set -euo pipefail

MINDSYNC_ACCOUNT="${MINDSYNC_USERNAME:-}"
KEYCHAIN_SERVICE="com.mindsync.mcp"

if [[ -z "${MINDSYNC_ACCOUNT}" ]]; then
  print -u2 "MINDSYNC_USERNAME is required; set it for the account you want to store in Keychain."
  exit 2
fi

echo "将为 MindSync 账号 ${MINDSYNC_ACCOUNT} 保存密码。"
echo "密码只进入 macOS 登录钥匙串，不会写入项目、MCP 配置或终端历史。"

/usr/bin/security add-generic-password \
  -U \
  -a "${MINDSYNC_ACCOUNT}" \
  -s "${KEYCHAIN_SERVICE}" \
  -l "MindSync MCP (${MINDSYNC_ACCOUNT})" \
  -j "MindSync MCP automatic login" \
  -w

/usr/bin/security find-generic-password \
  -a "${MINDSYNC_ACCOUNT}" \
  -s "${KEYCHAIN_SERVICE}" >/dev/null

echo "MindSync MCP 钥匙串凭证已配置。"
