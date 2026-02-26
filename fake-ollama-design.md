# fake-ollama 設計書

## 概要

Solaris 環境では Ollama が動作しないため、`ollama` コマンドのドロップイン置き換えとして
`fake-ollama.py` を実装する。

- `vibe-coder.py` は変更ゼロ
- `ollama serve` / `ollama pull` の CLI インターフェースを再現
- `/api/chat` 等の Ollama native HTTP API を実装
- 内部的には OpenAI API 互換バックエンド (port 4000) に変換してプロキシ

## アーキテクチャ

```
Solaris マシン:

  install.sh
    └─ fake-ollama.py を ~/.local/lib/vibe-local/ にコピー

  vibe-local.sh
    ├─ python3 ~/.local/lib/vibe-local/fake-ollama.py serve  ← 直接起動
    └─ vibe-coder.py 起動   (OLLAMA_HOST=http://localhost:11434)

  vibe-coder.py ──── Ollama native API ────→ fake-ollama.py
                      (localhost:11434)             │
                                         スレッドプール (ThreadingMixIn)
                                         コネクションプール (_ConnectionPool)
                                         OPENAI_API_KEY
                                         OPENAI_BASE_URL
                                                   │
                                                   ↓
                                         OpenAI 互換バックエンド
                                         (例: LM Studio / vLLM / LiteLLM)

## CLI インターフェース

### `ollama --version` / `ollama version`

```
ollama version 0.5.0
```

バージョンは固定文字列を返す。`detect_tool_streaming()` が semver ≥ 0.5 を要求するため `0.5.0` とする。

### `ollama serve`

Pure Python の HTTP サーバーを起動し、`OLLAMA_HOST:OLLAMA_PORT` でリッスンする。
`ThreadingMixIn` によりマルチスレッド化され、複数リクエストを並行処理する。
`daemon_threads=True` によりサーバーを Ctrl-C で即座に停止できる。

### `ollama pull <model>`

fake の pull アニメーションを表示し、`/api/pull` に POST して成功を返す。
実際のダウンロードは行わない (バックエンドに既にモデルが存在する前提)。

### `ollama list`

バックエンドの `GET /v1/models` を呼び出してモデル一覧を表示する。

## HTTP API エンドポイント

### `GET /api/version`

**処理**: 固定レスポンスを返す

**レスポンス**:
```json
{"version": "0.5.0"}
```

**用途**: `OllamaClient.detect_tool_streaming()` が semver ≥ 0.5.0 を確認するために呼ぶ。

---

### `GET /api/tags`

**処理**: バックエンドの `GET /v1/models` を呼び出し、Ollama 形式に変換

**バックエンドレスポンス (OpenAI)**:
```json
{"data": [{"id": "gpt-4o"}, {"id": "gpt-4o-mini"}]}
```

**返却 (Ollama)**:
```json
{
  "models": [
    {"name": "gpt-4o",      "modified_at": "2024-01-01T00:00:00Z", "size": 0},
    {"name": "gpt-4o-mini", "modified_at": "2024-01-01T00:00:00Z", "size": 0}
  ]
}
```

**用途**: `check_connection()`, `Config._query_installed_models()`, `vibe-local.sh` (curl で確認)

---

### `POST /api/chat`

**処理**: Ollama native → OpenAI 変換、レスポンスを OpenAI SSE → Ollama NDJSON に変換

#### リクエスト変換 (Ollama native → OpenAI)

```
Ollama native:
{
  "model": "gpt-4o",
  "messages": [...],
  "stream": true,
  "keep_alive": -1,
  "options": {
    "num_ctx": 32768,
    "num_predict": 8192,
    "temperature": 0.7
  },
  "tools": [...]
}

↓ 変換

OpenAI:
{
  "model": "gpt-4o",
  "messages": [...],      ← tool_calls.function.arguments: dict → str
  "stream": true,
  "max_tokens": 8192,     ← options.num_predict
  "temperature": 0.7,     ← options.temperature
  "tools": [...]
}
Headers: {"Authorization": "Bearer {OPENAI_API_KEY}"}
```

**messages の変換**: `tool_calls[].function.arguments` が Ollama native では dict だが
OpenAI では文字列 (JSON) のため `json.dumps()` で変換する。

#### レスポンス変換 (ストリーミング)

OpenAI SSE (`data: {...}\n\n`) を Ollama NDJSON (`{...}\n`) に変換して逐次返却する。
レスポンスヘッダーは以下を付与する:

| ヘッダー | 値 | 理由 |
|---|---|---|
| `Content-Type` | `application/x-ndjson` | NDJSON フォーマットを明示 |
| `Cache-Control` | `no-cache` | 中間キャッシュによるバッファリング防止 |
| `Connection` | `close` | ストリーム終端を EOF で通知 (`Transfer-Encoding: chunked` 未使用のため) |

```
OpenAI SSE chunk:
data: {"choices": [{"delta": {"content": "Hello"}, "finish_reason": null}]}

↓ 変換

Ollama NDJSON:
{"message": {"role": "assistant", "content": "Hello"}, "done": false}
```

```
OpenAI SSE chunk (tool call):
data: {"choices": [{"delta": {"tool_calls": [{"index":0,"function":{"name":"Bash","arguments":"{\"command\":\"ls\"}"}}]}}]}

↓ 変換

Ollama NDJSON:
{"message": {"role": "assistant", "tool_calls": [{"function": {"name": "Bash", "arguments": {"command": "ls"}}}]}, "done": false}
```

tool_calls の `arguments` は Ollama native では dict のため、OpenAI の文字列を `json.loads()` で変換する。

```
OpenAI SSE 終端:
data: [DONE]

↓ 変換

Ollama NDJSON 終端:
{"message": {"role": "assistant", "content": ""}, "done": true, "prompt_eval_count": 0, "eval_count": 0}
```

#### レスポンス変換 (非ストリーミング)

```
OpenAI:
{"choices": [{"message": {"role": "assistant", "content": "Hi", "tool_calls": [...]}}], "usage": {...}}

↓ 変換

Ollama native:
{
  "message": {"role": "assistant", "content": "Hi", "tool_calls": [...]},
  "done": true,
  "prompt_eval_count": 10,
  "eval_count": 5
}
```

---

### `POST /api/tokenize`

**処理**: `len(text) // 4` で近似トークン数を計算し fake tokens 配列を返す

**リクエスト**:
```json
{"model": "gpt-4o", "text": "Hello world"}
```

**レスポンス**:
```json
{"tokens": [1, 2]}
```

---

### `POST /api/pull`

**処理**: no-op。即座に success を返す

**レスポンス** (NDJSON):
```
{"status": "pulling manifest"}
{"status": "success"}
```

---

### `POST /api/embed`

**処理**: バックエンドの `POST /v1/embeddings` に変換 (RAG, Ollama ≥ 0.4 用)

**リクエスト (Ollama)**:
```json
{"model": "nomic-embed-text", "input": "Hello"}
```

**バックエンドリクエスト (OpenAI)**:
```json
{"model": "nomic-embed-text", "input": "Hello"}
```

**バックエンドレスポンス (OpenAI)**:
```json
{"data": [{"embedding": [0.1, 0.2, ...]}]}
```

**返却 (Ollama)**:
```json
{"embeddings": [[0.1, 0.2, ...]]}
```

---

### `POST /api/embeddings`

**処理**: バックエンドの `POST /v1/embeddings` に変換 (RAG fallback, 旧 Ollama 互換)

**リクエスト (Ollama)**:
```json
{"model": "nomic-embed-text", "prompt": "Hello"}
```

`prompt` フィールドを `input` に変換してバックエンドに送信。

**返却 (Ollama)**:
```json
{"embedding": [0.1, 0.2, ...]}
```

---

### `DELETE /api/delete`

**処理**: no-op。モデルの削除リクエストを受け取るが実際には何もしない

**レスポンス**:
```json
{"status": "ok"}
```

未知のパスへの DELETE リクエストは 404 を返す。

---

## パフォーマンス設計

### マルチスレッド化

`ThreadingMixIn` + `daemon_threads = True` により、vibe-coder からの並行リクエストをブロックせずに処理する。

### コネクションプール (`_ConnectionPool`)

`http.client.HTTP(S)Connection` を最大 8 本保持するプール。
`_backend_request` / `_backend_stream` の両方から利用される。

- 必要時にプールに空きがなければ新規コネクションを作成する
- `resp.will_close == False` の場合はコネクションをプールに返却、それ以外はクローズ
- 接続失敗時は 1 回リトライ、それでも失敗したら 500 を返す
- HTTPS バックエンドの場合は `HTTPSConnection` を自動選択

### アクセスログ制御

`LOG_LEVEL=WARNING` 以上でアクセスログを抱制、`INFO`以下では stderr に出力する。

---

## ファイル構成

| ファイル | 役割 |
|---|---|
| `fake-ollama.py` | 本体 (新規作成) |
| `vibe-local.sh` | IS_SOLARIS 分岐、OPENAI_* 変数追加 |
| `install.sh` | Solaris 向けインストール処理追加 |
| `patches/solaris-support.patch` | main ブランチへの差分パッチ (再生成) |

## install.sh でのインストール方法

`fake-ollama.py` は `ollama` コマンドとして PATH に置かれるのではなく、
`~/.local/lib/vibe-local/` にコピーされ、`vibe-local.sh` が直接 `python3` で起動する。

```bash
# IS_SOLARIS=1 のとき install.sh が行う処理
LIB_DIR="$HOME/.local/lib/vibe-local"
mkdir -p "$LIB_DIR"
cp fake-ollama.py "$LIB_DIR/"
```

手動で配置する場合:
```bash
mkdir -p ~/.local/lib/vibe-local
cp fake-ollama.py ~/.local/lib/vibe-local/
```

## vibe-local.sh への変更点

```bash
# 追加する環境変数 (ユーザが設定するもの)
OPENAI_API_KEY="${OPENAI_API_KEY:-}"
OPENAI_BASE_URL="${OPENAI_BASE_URL:-http://localhost:4000}"

# fake-ollama プロセス管理 (終了時に自動 kill)
_FAKE_OLLAMA_PID=""

_cleanup_fake_ollama() {
    if [ -n "$_FAKE_OLLAMA_PID" ] && kill -0 "$_FAKE_OLLAMA_PID" 2>/dev/null; then
        kill "$_FAKE_OLLAMA_PID" 2>/dev/null || true
    fi
}

trap '_cleanup_fake_ollama' EXIT INT TERM

# ensure_ollama() 内に追加
if [ "$IS_SOLARIS" = "1" ]; then
    ensure_fake_ollama  # fake-ollama が listen するまで待機
    return
fi
```

`ensure_fake_ollama()` は Python プロセス起動直後に `_FAKE_OLLAMA_PID=$!` で PID を保存する。
`trap` により vibe-local の正常終了・Ctrl-C・SIGTERM のいずれでも fake-ollama が自動停止する。
vibe-local 起動前から fake-ollama が既に動作していた場合 (`curl` で起動確認済み) は PID を保存しないため、外部プロセスは kill されない。

## セキュリティ考慮事項

- `OPENAI_API_KEY` のログ出力禁止 (起動メッセージでは末尾4文字のみ表示)
- バインドは `OLLAMA_HOST` のみ、デフォルトは `127.0.0.1` (外部からのアクセス不可)
- バックエンド URL は `OPENAI_BASE_URL` のみ。設定ファイル経由で設定すること (任意 URL のインジェクション不可)

## 既存スクリプトからの変更点

ベース: `/Users/kazus/ai_work/Plan/fake-ollama/ollama`

| 項目 | 変更前 | 変更後 |
|---|---|---|
| `cmd_serve()` の実装 | Node.js (`server.js`) を subprocess 起動 | Pure Python HTTPServer に置き換え |
| `OPENAI_KEY` | Node.js の `--openai-key` 引数に渡す | `OPENAI_API_KEY` に統一 |
| `OPENAI_PORT` のデフォルト | `443` | `4000` |
| `OLLAMA_CONNECTOR_PATH` | 必須 (Node.js server.js のパス) | 削除 |
| Node.js 依存 | あり | なし (Pure Python) |
