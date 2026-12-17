#!/usr/bin/env bash
# Exercise a running bridge against a live gateway as one signed-in user.
#   1. Open $BASE_URL/login in a browser, sign in with Okta, copy the bridge token.
#   2. BRIDGE_TOKEN=bgw_... ./scripts/smoke_test.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:4000}"
MODEL="${MODEL:-bedrock-claude-haiku}"
: "${BRIDGE_TOKEN:?Set BRIDGE_TOKEN to the token shown after signing in at $BASE_URL/login}"
AUTH=(-H "Authorization: Bearer $BRIDGE_TOKEN")

echo "== whoami";            curl -sS "$BASE_URL/v1/session" "${AUTH[@]}" | python3 -m json.tool
echo "== models";            curl -sS "$BASE_URL/v1/models" "${AUTH[@]}" | python3 -m json.tool
echo "== chat ($MODEL)"
curl -sS "$BASE_URL/v1/chat/completions" "${AUTH[@]}" -H "Content-Type: application/json" \
  -d "{\"model\":\"$MODEL\",\"messages\":[{\"role\":\"user\",\"content\":\"Reply with exactly: pong\"}],\"max_tokens\":32}" \
  | python3 -m json.tool
echo "== chat stream ($MODEL)"
curl -sSN "$BASE_URL/v1/chat/completions" "${AUTH[@]}" -H "Content-Type: application/json" \
  -d "{\"model\":\"$MODEL\",\"stream\":true,\"stream_options\":{\"include_usage\":true},\"messages\":[{\"role\":\"user\",\"content\":\"Count to 3\"}]}"
