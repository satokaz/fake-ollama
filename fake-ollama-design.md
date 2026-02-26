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
    └─ fake-ollama.py を /usr/local/bin/ollama としてインストール

  vibe-local.sh
    ├─ ollama serve          ← fake-ollama が受け取る
    └─ vibe-coder.py 起動   (OLLAMA_HOST=http://localhost:11434)

  vibe-coder.py ──── Ollama native API ────→ fake-ollama.py
                      (localhost:11434)             │
                                           OPENAI_API_KEY
                                           OPENAI_HOST / OPENAI_PORT
                                                     │
                                                     ↓
                                           OpenAI 互換バックエンド
                                           (例: LM Studio / vLLM)
                                           http://localhost:4000/v1
```

## 環境変数

| 変数 | デフォルト | 説明 |
|---|---|---|
| `OPENAI_API_KEY` | (必須) | バックエンドの API キー |
| `OPENAI_HOST` | `http://localhost` | バックエンドホスト (プロトコル含む) |
| `OPENAI_PORT` | `4000` | バックエンドポート |
| `OLLAMA_HOST` | `localhost` | fake-ollama がバインドするホスト名 |
| `OLLAMA_PORT` | `11434` | fake-ollama がリッスンするポート |

バックエンドの base URL は `{OPENAI_HOST}:{OPENAI_PORT}/v1` として組み立てる。

## CLI インターフェース

### `ollama --version` / `ollama version`

```
ollama version 0.5.0
```

バージョンは固定文字列を返す。`detect_tool_streaming()` が semver ≥ 0.5 を要求するため `0.5.0` とする。

### `ollama serve`

Pure Python の HTTP サーバー (`http.server.HTTPServer`) を起動し、`OLLAMA_HOST:OLLAMA_PORT` でリッスンする。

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

### `GET /api/embed`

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

## ファイル構成

| ファイル | 役割 |
|---|---|
| `fake-ollama.py` | 本体 (新規作成) |
| `vibe-local.sh` | IS_SOLARIS 分岐、OPENAI_* 変数追加 |
| `install.sh` | Solaris 向けインストール処理追加 |
| `patches/solaris-support.patch` | main ブランチへの差分パッチ (再生成) |

## install.sh でのインストール方法

```bash
# IS_SOLARIS=1 のとき
INSTALL_DIR="$HOME/.local/bin"  # または /usr/local/bin (権限があれば)
mkdir -p "$INSTALL_DIR"
cp fake-ollama.py "$INSTALL_DIR/ollama"
chmod +x "$INSTALL_DIR/ollama"
```

## vibe-local.sh への変更点

```bash
# 追加する環境変数 (ユーザが設定するもの)
OPENAI_API_KEY="${OPENAI_API_KEY:-}"
OPENAI_HOST="${OPENAI_HOST:-http://localhost}"
OPENAI_PORT="${OPENAI_PORT:-4000}"

# ensure_ollama() 内に追加
if [ "$IS_SOLARIS" = "1" ]; then
    ensure_fake_ollama  # fake-ollama が listen するまで待機
    return
fi
```

## セキュリティ考慮事項

- `OPENAI_API_KEY` のログ出力禁止 (起動メッセージでは末尾4文字のみ表示)
- バインドは `127.0.0.1` のみ (外部からのアクセス不可)
- バックエンド URL は `OPENAI_HOST` + `OPENAI_PORT` の組み合わせのみ (任意 URL 指定不可)

## 既存スクリプトからの変更点

ベース: `/Users/kazus/ai_work/Plan/fake-ollama/ollama`

| 項目 | 変更前 | 変更後 |
|---|---|---|
| `cmd_serve()` の実装 | Node.js (`server.js`) を subprocess 起動 | Pure Python HTTPServer に置き換え |
| `OPENAI_KEY` | Node.js の `--openai-key` 引数に渡す | `OPENAI_API_KEY` に統一 |
| `OPENAI_PORT` のデフォルト | `443` | `4000` |
| `OLLAMA_CONNECTOR_PATH` | 必須 (Node.js server.js のパス) | 削除 |
| Node.js 依存 | あり | なし (Pure Python) |
