#!/usr/bin/env bash
# test_api_curl.sh — fake-ollama 全エンドポイントの curl テストスクリプト
#
# 使い方:
#   chmod +x test_api_curl.sh
#   ./test_api_curl.sh                     # デフォルト: localhost:11434
#   ./test_api_curl.sh 11434 qwen3:8b      # ポート + モデル指定
#   ./test_api_curl.sh 11430               # 本物の Ollama をテスト

set -euo pipefail

HOST="localhost"
PORT="${1:-11434}"
MODEL="${2:-qwen3:8b}"
BASE="http://${HOST}:${PORT}"

# ── カラー出力 ─────────────────────────────────────────
GREEN="\033[32m"
RED="\033[31m"
YELLOW="\033[33m"
CYAN="\033[36m"
DIM="\033[2m"
RESET="\033[0m"

PASS=0
FAIL=0

pass()    { echo -e "  ${GREEN}✓${RESET} $1"; PASS=$((PASS+1)); }
fail()    { echo -e "  ${RED}✗${RESET} $1"; FAIL=$((FAIL+1)); }
section() { echo -e "\n${CYAN}── $1 ──${RESET}"; }
detail()  { echo -e "  ${DIM}$1${RESET}"; }

check_status() {
    local label="$1" expected="$2" actual="$3"
    if [ "$actual" -eq "$expected" ]; then
        pass "$label (HTTP $actual)"
    else
        fail "$label (expected $expected, got $actual)"
    fi
}

check_field() {
    local label="$1" field="$2" body="$3"
    if echo "$body" | grep -q "\"${field}\""; then
        pass "$label (.${field} 存在)"
    else
        fail "$label (.${field} が見つからない)"
        detail "body: $(echo "$body" | head -c 200)"
    fi
}

echo -e "${CYAN}═══════════════════════════════════════════${RESET}"
echo -e "${CYAN}  fake-ollama API テスト${RESET}"
echo -e "${CYAN}  target : ${BASE}${RESET}"
echo -e "${CYAN}  model  : ${MODEL}${RESET}"
echo -e "${CYAN}═══════════════════════════════════════════${RESET}"

# ─────────────────────────────────────────────────────────
# GET /api/version
# ─────────────────────────────────────────────────────────
section "GET /api/version"
resp=$(curl -s -w "\n%{http_code}" "${BASE}/api/version")
body=$(echo "$resp" | sed '$d')
code=$(echo "$resp" | tail -n 1)
check_status "/api/version" 200 "$code"
check_field  "/api/version" "version" "$body"
detail "→ $body"

# ─────────────────────────────────────────────────────────
# GET /api/tags
# ─────────────────────────────────────────────────────────
section "GET /api/tags"
resp=$(curl -s -w "\n%{http_code}" "${BASE}/api/tags")
body=$(echo "$resp" | sed '$d')
code=$(echo "$resp" | tail -n 1)
check_status "/api/tags" 200 "$code"
check_field  "/api/tags" "models" "$body"
detail "→ $(echo "$body" | head -c 200)"

# ─────────────────────────────────────────────────────────
# GET /api/ps
# ─────────────────────────────────────────────────────────
section "GET /api/ps"
resp=$(curl -s -w "\n%{http_code}" "${BASE}/api/ps")
body=$(echo "$resp" | sed '$d')
code=$(echo "$resp" | tail -n 1)
# Ollama モード: 200 / OpenAI モード: 501
if [ "$code" -eq 200 ] || [ "$code" -eq 501 ]; then
    pass "/api/ps (HTTP $code)"
else
    fail "/api/ps (expected 200 or 501, got $code)"
fi
detail "→ $body"

# ─────────────────────────────────────────────────────────
# POST /api/chat (non-streaming)
# ─────────────────────────────────────────────────────────
section "POST /api/chat (stream=false)"
payload=$(cat <<EOF
{
  "model": "${MODEL}",
  "messages": [{"role": "user", "content": "hello"}],
  "stream": false
}
EOF
)
resp=$(curl -s -w "\n%{http_code}" -X POST "${BASE}/api/chat" \
    -H "Content-Type: application/json" -d "$payload")
body=$(echo "$resp" | sed '$d')
code=$(echo "$resp" | tail -n 1)
check_status "/api/chat (non-stream)" 200 "$code"
check_field  "/api/chat (non-stream)" "message" "$body"
detail "→ $(echo "$body" | head -c 200)"

# ─────────────────────────────────────────────────────────
# POST /api/chat (streaming)
# ─────────────────────────────────────────────────────────
section "POST /api/chat (stream=true)"
payload=$(cat <<EOF
{
  "model": "${MODEL}",
  "messages": [{"role": "user", "content": "hi"}],
  "stream": true
}
EOF
)
body=$(curl -s -X POST "${BASE}/api/chat" \
    -H "Content-Type: application/json" -d "$payload" \
    --max-time 60)
if echo "$body" | grep -q '"done":true'; then
    pass "/api/chat (stream) — done:true 受信"
else
    fail "/api/chat (stream) — done:true が見つからない"
    detail "→ $(echo "$body" | head -c 300)"
fi

# ─────────────────────────────────────────────────────────
# POST /api/generate (non-streaming)
# ─────────────────────────────────────────────────────────
section "POST /api/generate (stream=false)"
payload=$(cat <<EOF
{
  "model": "${MODEL}",
  "prompt": "Say hi",
  "stream": false
}
EOF
)
resp=$(curl -s -w "\n%{http_code}" -X POST "${BASE}/api/generate" \
    -H "Content-Type: application/json" -d "$payload" \
    --max-time 60)
body=$(echo "$resp" | sed '$d')
code=$(echo "$resp" | tail -n 1)
if [ "$code" -eq 200 ] || [ "$code" -eq 501 ]; then
    pass "/api/generate (HTTP $code)"
else
    fail "/api/generate (expected 200 or 501, got $code)"
fi
detail "→ $(echo "$body" | head -c 200)"

# ─────────────────────────────────────────────────────────
# POST /api/tokenize
# ─────────────────────────────────────────────────────────
section "POST /api/tokenize"
payload='{"model": "'"${MODEL}"'", "text": "Hello world"}'
resp=$(curl -s -w "\n%{http_code}" -X POST "${BASE}/api/tokenize" \
    -H "Content-Type: application/json" -d "$payload")
body=$(echo "$resp" | sed '$d')
code=$(echo "$resp" | tail -n 1)
# Ollama バージョンによっては 404 を返す場合がある
if [ "$code" -eq 200 ]; then
    pass "/api/tokenize (HTTP 200)"
    check_field "/api/tokenize" "tokens" "$body"
elif [ "$code" -eq 404 ]; then
    pass "/api/tokenize (HTTP 404 — このバージョンでは未実装)"
else
    fail "/api/tokenize (expected 200 or 404, got $code)"
fi
detail "→ $body"

# ─────────────────────────────────────────────────────────
# POST /api/show
# ─────────────────────────────────────────────────────────
section "POST /api/show"
payload='{"name": "'"${MODEL}"'"}'
resp=$(curl -s -w "\n%{http_code}" -X POST "${BASE}/api/show" \
    -H "Content-Type: application/json" -d "$payload")
body=$(echo "$resp" | sed '$d')
code=$(echo "$resp" | tail -n 1)
if [ "$code" -eq 200 ] || [ "$code" -eq 501 ]; then
    pass "/api/show (HTTP $code)"
else
    fail "/api/show (expected 200 or 501, got $code)"
fi
detail "→ $(echo "$body" | head -c 200)"

# ─────────────────────────────────────────────────────────
# POST /api/pull
# ─────────────────────────────────────────────────────────
section "POST /api/pull"
payload='{"name": "'"${MODEL}"'", "stream": false}'
resp=$(curl -s -w "\n%{http_code}" -X POST "${BASE}/api/pull" \
    -H "Content-Type: application/json" -d "$payload" \
    --max-time 30)
body=$(echo "$resp" | sed '$d')
code=$(echo "$resp" | tail -n 1)
check_status "/api/pull" 200 "$code"
detail "→ $(echo "$body" | head -c 200)"

# ─────────────────────────────────────────────────────────
# POST /api/push
# ─────────────────────────────────────────────────────────
section "POST /api/push"
payload='{"name": "'"${MODEL}"'", "stream": false}'
resp=$(curl -s -w "\n%{http_code}" -X POST "${BASE}/api/push" \
    -H "Content-Type: application/json" -d "$payload" \
    --max-time 15)
body=$(echo "$resp" | sed '$d')
code=$(echo "$resp" | tail -n 1)
# 認証なしでは 4xx/5xx になるのが正常、パススルーを確認できればOK
if [ "$code" -ge 100 ] && [ "$code" -lt 600 ]; then
    pass "/api/push (HTTP $code — 認証なしのため auth エラーは正常)"
else
    fail "/api/push (no response)"
fi
detail "→ $(echo "$body" | head -c 200)"

# ─────────────────────────────────────────────────────────
# POST /api/create
# ─────────────────────────────────────────────────────────
section "POST /api/create"
# 新しい Ollama API では 'from' フィールドを使用 (旧: 'modelfile')
payload=$(cat <<EOF
{"model": "test-model", "from": "${MODEL}", "stream": false}
EOF
)
resp=$(curl -s -w "\n%{http_code}" -X POST "${BASE}/api/create" \
    -H "Content-Type: application/json" -d "$payload" \
    --max-time 30)
body=$(echo "$resp" | sed '$d')
code=$(echo "$resp" | tail -n 1)
if [ "$code" -eq 200 ] || [ "$code" -eq 501 ]; then
    pass "/api/create (HTTP $code)"
else
    fail "/api/create (expected 200 or 501, got $code)"
fi
detail "→ $(echo "$body" | head -c 200)"

# ─────────────────────────────────────────────────────────
# POST /api/copy
# ─────────────────────────────────────────────────────────
section "POST /api/copy"
payload='{"source": "'"${MODEL}"'", "destination": "test-copy"}'
resp=$(curl -s -w "\n%{http_code}" -X POST "${BASE}/api/copy" \
    -H "Content-Type: application/json" -d "$payload")
body=$(echo "$resp" | sed '$d')
code=$(echo "$resp" | tail -n 1)
if [ "$code" -eq 200 ] || [ "$code" -eq 501 ]; then
    pass "/api/copy (HTTP $code)"
else
    fail "/api/copy (expected 200 or 501, got $code)"
fi
detail "→ $body"

# ─────────────────────────────────────────────────────────
# POST /api/embed
# ─────────────────────────────────────────────────────────
section "POST /api/embed"
payload='{"model": "'"${MODEL}"'", "input": "Hello world"}'
resp=$(curl -s -w "\n%{http_code}" -X POST "${BASE}/api/embed" \
    -H "Content-Type: application/json" -d "$payload")
body=$(echo "$resp" | sed '$d')
code=$(echo "$resp" | tail -n 1)
# 言語モデルは埋め込み非対応のため 501/500 も正常
if [ "$code" -eq 200 ]; then
    pass "/api/embed (HTTP 200)"
    check_field "/api/embed" "embeddings" "$body"
elif [ "$code" -eq 501 ] || [ "$code" -eq 500 ]; then
    pass "/api/embed (HTTP $code — 埋め込み非対応モデルでは正常)"
else
    fail "/api/embed (expected 200/500/501, got $code)"
fi
detail "→ $(echo "$body" | head -c 100)..."

# ─────────────────────────────────────────────────────────
# POST /api/embeddings
# ─────────────────────────────────────────────────────────
section "POST /api/embeddings"
payload='{"model": "'"${MODEL}"'", "prompt": "Hello world"}'
resp=$(curl -s -w "\n%{http_code}" -X POST "${BASE}/api/embeddings" \
    -H "Content-Type: application/json" -d "$payload")
body=$(echo "$resp" | sed '$d')
code=$(echo "$resp" | tail -n 1)
# 言語モデルは埋め込み非対応のため 501/500 も正常
if [ "$code" -eq 200 ]; then
    pass "/api/embeddings (HTTP 200)"
    check_field "/api/embeddings" "embedding" "$body"
elif [ "$code" -eq 501 ] || [ "$code" -eq 500 ]; then
    pass "/api/embeddings (HTTP $code — 埋め込み非対応モデルでは正常)"
else
    fail "/api/embeddings (expected 200/500/501, got $code)"
fi
detail "→ $(echo "$body" | head -c 100)..."

# ─────────────────────────────────────────────────────────
# DELETE /api/delete
# ─────────────────────────────────────────────────────────
section "DELETE /api/delete"
payload='{"name": "test-copy"}'
resp=$(curl -s -w "\n%{http_code}" -X DELETE "${BASE}/api/delete" \
    -H "Content-Type: application/json" -d "$payload")
body=$(echo "$resp" | sed '$d')
code=$(echo "$resp" | tail -n 1)
check_status "/api/delete" 200 "$code"
detail "→ $body"

# ─────────────────────────────────────────────────────────
# 未定義エンドポイント → 404
# ─────────────────────────────────────────────────────────
section "未定義エンドポイント → 404"
resp=$(curl -s -w "\n%{http_code}" "${BASE}/api/unknown")
code=$(echo "$resp" | tail -n 1)
check_status "/api/unknown → 404" 404 "$code"

# ─────────────────────────────────────────────────────────
# 結果サマリー
# ─────────────────────────────────────────────────────────
echo -e "\n${CYAN}═══════════════════════════════════════════${RESET}"
echo -e "  結果: ${GREEN}${PASS} passed${RESET} / ${RED}${FAIL} failed${RESET}"
echo -e "${CYAN}═══════════════════════════════════════════${RESET}"
[ "$FAIL" -eq 0 ] && exit 0 || exit 1
