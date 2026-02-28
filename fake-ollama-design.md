# fake-ollama 設計書

> このドキュメントはコーディングエージェントによって自動生成されました。

## 概要

Solaris 環境では Ollama が動作しないため、`ollama` コマンドのドロップイン置き換えとして `fake-ollama.py` を実装する。

- `vibe-coder.py` は変更ゼロ
- `ollama serve` / `ollama pull` の CLI インターフェースを再現
- `/api/chat` 等の Ollama native HTTP API を実装
- **2モード**: バックエンドを起動時に自動判定し、OpenAI 互換変換モード or Ollama パススルーモードで動作
  - **OpenAI 互換変換モード** (デフォルト): Ollama Native API → OpenAI API 変換してプロキシ (LiteLLM 等)
  - **Ollama パススルーモード**: API 変換なしでバイト転送 (リモート Ollama サーバーへのテキスト転送)

## アーキテクチャ

```
Solaris マシン:

  vibe-coder.py ──── Ollama native API ────→ fake-ollama.py
                      (localhost:11434)             │
                                         スレッドプール (ThreadingMixIn)
                                         セマフォ (_MAX_THREADS = _POOL_SIZE)
                                         コネクションプール (_ConnectionPool)
                                         OPENAI_API_KEY
                                         OPENAI_BASE_URL
                                         POOL_SIZE (default: 8)
                                                   │
                                   ┌───────────┬───────────┐
                             [判定] /api/version プローブ
                                   │「 ollama 」      │「 openai 」
                                   ▼                 ▼
                     Ollamaパススルー       OpenAI互換変換
                     (バイト転送)            (JSON 変換)
                           │                 │
                           ▼                 ▼
              リモート Ollamaサーバー    OpenAI互換バックエンド
              (http://remote:11434)    (LiteLLM/vLLM/...)
```

## Ollama パススルーモード

### 概要

`OPENAI_BASE_URL` が Ollama ネイティブサーバー（`/api/version` に `version` キーを含む JSON を返す）を指している場合、起動時に自動検出して Ollama パススルーモードに切り替わる。

- **JSON 変換なし** — リクエスト/レスポンス共にバイトのまま転送
- **`_BACKEND_HTTP_PREFIX` を `""` にリセット** — `/v1` 接頭辞を付与しない (`/api/chat` → `/api/chat`)
- `OPENAI_API_KEY` は任意 — 設定されていれば `Authorization: Bearer ...` ヘッダを付与

### `_detect_backend_type()`

`cmd_serve()` 起動時に 1 回だけ呼に出される判定関数。

```
1. OPENAI_BASE_URL の /api/version に GET リクエスト
2. レスポンス JSON に "version" キーがあれば "ollama" を返す
3. 接続失敗 / 非 JSON / 4xx/5xx など → "openai" を返す
```

返値が `"ollama"` の場合:
- `_is_ollama_backend = True`
- `_BACKEND_HTTP_PREFIX = ""`

### パススルーハンドラー

| メソッド | 内容 |
|---|---|
| `_handle_passthrough_post(path)` | POST ボディをバイトのまま転送（非ストリーミング） |
| `_handle_passthrough_stream(path)` | POST ボディを転送し、SSE/NDJSON をストリーミング転送 |
| `_handle_passthrough_get(path)` | GET をバイトのまま転送 |
| `_handle_passthrough_delete(path)` | DELETE をバイトのまま転送 |

ストリーミング判定: リクエスト JSON の `stream` フィールドが `true` か否かで分岐。

### `_backend_request_raw(method, path, raw_body, *, inference)`

OpenAI 変換なしのローバイトリクエスト。プールからコネクションを取り出し、タイムアウト設定およびリトライも `_backend_request` と同じポリシー。
`inference=True` の場合は `_STREAM_TIMEOUT`、`False` は `_CONNECT_TIMEOUT` を適用する。

### `_backend_stream_raw(path, raw_body)`

SSE/NDJSON ストリーミングパススルー・ジェネレーター関数。バックエンドから受け取ったメッセージ比較性返送。クライアント切断ハンドリングは `_handle_chat_stream` と同じポリシー。

---

## CLI インターフェース

### `ollama --version` / `ollama version`

```
ollama version 0.5.0
```

バージョンは固定文字列を返す。`detect_tool_streaming()` が semver ≥ 0.5 を要求するため `0.5.0` とする。

### `ollama serve`

Pure Python の HTTP サーバーを起動し `OLLAMA_HOST:OLLAMA_PORT` でリッスンする。`ThreadingMixIn` でマルチスレッド化、`daemon_threads=True` で Ctrl-C 即停止。

### `ollama pull <model>`

pull アニメーションを表示して成功を返すだけ。実際のダウンロードはしない (モデルはバックエンド側にある前提)。

### `ollama list`

実行中の fake-ollama サーバーの `GET /api/tags` を呼び出してモデル一覧を表示する。
（旧実装はバックエンドに直接問い合わせていたが、現在はローカルサーバー経由に変更済み）

### `ollama -h` / `ollama --help`

`_probe_ollama_version_for_help()` でバックエンドの `/api/version` を 2 秒タイムアウトでプローブし:

- **Ollama バックエンド検出時**: `fake-ollama [passthrough → Ollama X.Y.Z]` ヘッダー付きで実装されていないコマンドを `(Not implemented)` ラベル付きで一覧表示する
- **OpenAI 互換 / 未起動時**: コンパクトな従来ヘルプを表示する

`_probe_ollama_version_for_help()` は `_detect_backend_type()` より短い 2 秒タイムアウトを使い、`serve` 起動前に呼ばれてもブロックしない。

## 環境変数

| 変数 | デフォルト | 説明 |
|---|---|---|
| `OPENAI_API_KEY` | — | バックエンド認証キー (必須) |
| `OPENAI_BASE_URL` | `http://localhost:4000` | OpenAI 互換バックエンドの URL |
| `OLLAMA_HOST` | `localhost` | fake-ollama がバインドするホスト |
| `OLLAMA_PORT` | `11434` | fake-ollama がリッスンするポート |
| `LOG_LEVEL` | `INFO` | ログ詳細度 (`DEBUG`/`INFO`/`WARNING`/`ERROR`) |
| `POOL_SIZE` | `8` | バックエンド接続プールサイズ兼スレッド上限 (**単一ノブ**: `_MAX_THREADS` は常にここから派生) |

## HTTP API エンドポイント

### `GET /api/version`

固定値 `{"version": "0.5.0"}` を返す。`OllamaClient.detect_tool_streaming()` が semver ≥ 0.5.0 確認のために呼ぶ。

---

### `GET /api/tags`

バックエンドの `GET /v1/models` を呼んで Ollama 形式に変換する。`check_connection()`・`Config._query_installed_models()`・`vibe-local.sh`（curl 確認）が使う。

バックエンド (OpenAI):
```json
{"data": [{"id": "gpt-4o"}, {"id": "gpt-4o-mini"}]}
```

返却:
```json
{
  "models": [
    {"name": "gpt-4o",      "modified_at": "2024-01-01T00:00:00Z", "size": 0},
    {"name": "gpt-4o-mini", "modified_at": "2024-01-01T00:00:00Z", "size": 0}
  ]
}
```

---

### `GET /api/ps`

**OpenAI 変換モード**: `501 Not Implemented` を返す。

**Ollama パススルーモード**: `/api/ps` を転送する。

---

### `POST /api/chat`

Ollama native リクエストを OpenAI 形式に変換し、レスポンス (OpenAI SSE) を Ollama NDJSON に変換して返す。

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
  "messages": [...],              ← tool_calls.function.arguments: dict → str
                                  ← images → content[{type:image_url}]
  "stream": true,
  "max_tokens": 8192,             ← options.num_predict
  "temperature": 0.7,             ← options.temperature
  "tools": [...],
  "stream_options": {"include_usage": true}  ← stream=true のとき追加
}
Headers: {"Authorization": "Bearer {OPENAI_API_KEY}"}
```

**messages の変換**:
- `tool_calls[].function.arguments` が Ollama native では dict だが OpenAI では文字列 (JSON) のため `json.dumps()` で変換する。
- `images` フィールド (Ollama multipart) は `content` 配列の `image_url` エントリに変換する。
- `assistant.tool_calls` に `id` が欠けている場合、直後の `tool` メッセージの `tool_call_id` から補完する。
- `stream_options: {include_usage: true}` を追加することで、バックエンドが SSE の末尾チャンクに usage を含めて返すよう要求する。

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

tool_calls は OpenAI streaming では `arguments` が複数チャンクに分割される。
`_ToolCallMerger` クラスが全チャンクを `index` 別に蓄積し、`finish_reason` チャンク到着時に
complete な tool_calls を一括で Ollama NDJSON として emit する。

```
OpenAI SSE chunks (tool call, 複数に分割):
data: {"choices": [{"delta": {"tool_calls": [{"index":0,"id":"call_abc","function":{"name":"Bash","arguments":""}}]}}]}
data: {"choices": [{"delta": {"tool_calls": [{"index":0,"function":{"arguments":"{\"command\":\"ls\"}"}}]}}]}
data: {"choices": [{"finish_reason": "tool_calls"}]}

↓ _ToolCallMerger が蓄積・変換

Ollama NDJSON:
{"message": {"role": "assistant", "content": "", "tool_calls": [{"id": "call_abc", "type": "function", "function": {"name": "Bash", "arguments": {"command": "ls"}}}]}, "done": false}
```

tool_calls の `arguments` は OpenAI 文字列を `json.loads()` で dict に戻す。
`id` / `type` は vibe-coder の履歴管理 (tool_call_id 照合) のため保持する。

**usage 伝播パターン**:

`stream_options.include_usage=true` で OpenAI は `finish_reason` チャンクとは別の後続チャンクで usage を送る。
`_handle_chat_stream()` は全チャンクから usage を収集し (`accumulated_usage`)、
`_ToolCallMerger` が emit する done sentinel をバッファ (`pending_done_data`) に保留して
`[DONE]` 到着後に usage を上書きしてから送信する。

```
OpenAI SSE 終端:
data: {"choices": [{"finish_reason": "stop"}]}   ← done sentinel (usage なし)
data: {"usage": {"prompt_tokens": 10, "completion_tokens": 5}}  ← usage チャンク
data: [DONE]

↓ 変換

Ollama NDJSON 終端:
{"message": {"role": "assistant", "content": ""}, "done": true, "done_reason": "stop", "prompt_eval_count": 10, "eval_count": 5}
```

`done_reason` は `finish_reason` から正規化: `stop` / `tool_calls` / `length` を保持、それ以外は `stop` に倒す。

#### レスポンス変換 (非ストリーミング)

```
OpenAI:
{"choices": [{"message": {"role": "assistant", "content": "Hi", "tool_calls": [...]}, "finish_reason": "stop"}], "usage": {...}}

↓ 変換

Ollama native:
{
  "message": {"role": "assistant", "content": "Hi", "tool_calls": [...]},
  "done": true,
  "done_reason": "stop",
  "prompt_eval_count": 10,
  "eval_count": 5
}
```

`tool_calls[].function.arguments` は OpenAI 文字列から dict に `json.loads()` で変換する。
`id` / `type` フィールドは vibe-coder の tool_call_id 照合のため保持する。

---

### `POST /api/generate`

**OpenAI 変換モード**: `501 Not Implemented` を返す。

**Ollama パススルーモード**: `stream` フィールドに応じて `_handle_passthrough_stream` / `_handle_passthrough_post` を呼び出す。

---

### `POST /api/tokenize`

バックエンドの `POST /v1/tokenize` に投げる。非対応なら `len(text) // 4` で近似する。

1. バックエンドに `POST /v1/tokenize` を送信する。
2. レスポンス `{"tokens": [...]}` が返れば、そのまま vibe-coder に返却する。
3. 404 またはエラーの場合: `_tokenize_backend_unsupported = True` をセットし、
   WARNING を一度だけ出力する。以降の呼び出しではバックエンド委譲をスキップする。
4. フォールバック: `n = max(1, len(text) // 4)` で `[0, 1, ..., n-1]` を返す。
   (非 ASCII / コードテキストでは不正確; qwen3 等は UTF-8 文字ベースのため実際のトークン数とずれる)

リクエスト:
```json
{"model": "gpt-4o", "text": "Hello world"}
```

レスポンス:
```json
{"tokens": [0, 1, 2]}
```

---

### `POST /api/show`

**OpenAI 変換モード**: `501 Not Implemented` を返す。

**Ollama パススルーモード**: `/api/show` を転送する。

---

### `POST /api/pull`

**OpenAI 変換モード**: no-op。レスポンス (NDJSON):
```
{"status": "pulling manifest"}
{"status": "success"}
```

**Ollama パススルーモード**: `stream` フィールドに応じて `_handle_passthrough_stream` / `_handle_passthrough_post` を呼び出す。

---

### `POST /api/push`

**OpenAI 変換モード**: `501 Not Implemented` を返す。

**Ollama パススルーモード**: `stream` フィールドに応じて `_handle_passthrough_stream` / `_handle_passthrough_post` を呼び出す。

---

### `POST /api/create`

**OpenAI 変換モード**: `501 Not Implemented` を返す。

**Ollama パススルーモード**: `stream` フィールドに応じて `_handle_passthrough_stream` / `_handle_passthrough_post` を呼び出す。

---

### `POST /api/copy`

**OpenAI 変換モード**: `501 Not Implemented` を返す。

**Ollama パススルーモード**: `/api/copy` を転送する。

---

### `POST /api/embed`

**OpenAI 変換モード**: バックエンドの `POST /v1/embeddings` に変換する (RAG, Ollama ≥ 0.4 用)。

リクエスト (Ollama):
```json
{"model": "nomic-embed-text", "input": "Hello"}
```

バックエンド (OpenAI):
```json
{"model": "nomic-embed-text", "input": "Hello"}
```

レスポンス (OpenAI):
```json
{"data": [{"embedding": [0.1, 0.2, ...]}]}
```

返却:
```json
{"embeddings": [[0.1, 0.2, ...]]}
```

**Ollama パススルーモード**: `/api/embed` を転送する。

---

### `POST /api/embeddings`

**OpenAI 変換モード**: バックエンドの `POST /v1/embeddings` に変換する (RAG fallback, 旧 Ollama 互換)。

リクエスト (Ollama):
```json
{"model": "nomic-embed-text", "prompt": "Hello"}
```

`prompt` を `input` に変換してバックエンドに送る。

返却:
```json
{"embedding": [0.1, 0.2, ...]}
```

**Ollama パススルーモード**: `/api/embeddings` を転送する。

---

### `DELETE /api/delete`

**OpenAI 変換モード**: no-op。削除リクエストを受け付けるが何もしない。

レスポンス:
```json
{"status": "ok"}
```

**Ollama パススルーモード**: `/api/delete` を転送する。

---

## パフォーマンス設計

### 並行性モデルと同時接続上限

`ThreadingMixIn` + `daemon_threads = True` により、vibe-coder からの並行リクエストを並行処理する。
上限を超えた接続は即座に HTTP 503 を返してスレッドを生成しない。

```
通常時  : 1 concurrent request (逐次 LLM 呼び出し)
ピーク  : 最大 8 (SubAgent 4 × Chat+RAG 各 2 接続)
デフォルト上限: _MAX_THREADS = _POOL_SIZE = 8
```

上限の調整: `POOL_SIZE` 環境変数で変更すると `_POOL_SIZE` と `_MAX_THREADS` が同時に変わる
(**単一ノブ設計**)。`_MAX_THREADS > _POOL_SIZE` にすると超過スレッドが毎回新規 TCP 接続を
作成し TIME_WAIT が Solaris で蓄積するため、両者は常に等しくする必要がある。

実装: `_ThreadedServer.process_request()` で `_thread_semaphore.acquire(blocking=False)`。
拒否時はソケットに直接 HTTP 503 を書き込んで閉じ、スレッドを生成しない。

### コネクションプール (`_ConnectionPool`)

`http.client.HTTP(S)Connection` を最大 `_POOL_SIZE` 本保持するプール。
`_backend_request` (非ストリーミング) / `_backend_stream` (SSE) の両方から利用される。

- プールキューが空の場合は新規コネクションを作成する (`queue.Empty` → `_make()`)
- 接続失敗時は 1 回リトライ、それでも失敗したら 500 を返す
- HTTPS バックエンドの場合は `HTTPSConnection` を自動選択

**`_is_alive()`**: プールから取り出したコネクションの生存確認に `select.select([sock], [], [], 0)` を使う。
`setblocking()` を呼ばずソケット状態を変更しないため、将来の async 化やスレッド競合に安全。

**プール返却ポリシー**:
- 非ストリーミング (`_backend_request`): `resp.will_close == False` であればプールに返却。
- ストリーミング (`_handle_chat_stream`): 正常完了・途中切断いずれの場合も `conn.close()`。
  SSE 終端 (`[DONE]`) 後は chunked terminator が未読のまま残るため `resp.read()` ドレインを
  行うと最大 `_STREAM_TIMEOUT` (120s) ブロックする可能性がある。
  LLM レイテンシに比べ新規 TCP 接続コスト (< 1ms) は無視できるため、ドレインは省略する。
- `release()` 時: `sock.settimeout(_CONNECT_TIMEOUT)` でタイムアウトをリセットして返却。
  SSE 中に延長した `_STREAM_TIMEOUT` が次の非ストリーミングリクエストに漏れないようにする。

### タイムアウトポリシー

| 定数 | 値 | 適用範囲 |
|---|---|---|
| `_CONNECT_TIMEOUT` | 10s | TCP connect + 非ストリーミング reads (モデル一覧・tokenize 等) |
| `_STREAM_TIMEOUT` | 120s | SSE per-recv (`sock.settimeout`) — LLM 推論中の無音期間を許容 |

`_CONNECT_TIMEOUT = 10s` の根拠: unreachable backend (firewall drop) でスレッドが 10s 以上
ブロックしないようにする。300s では全スレッドが詰まりうる。

`_STREAM_TIMEOUT = 120s` の根拠: qwen3 / thinking モデルは first token まで 30–90s かかることがある。
短くすると正当なリクエストがタイムアウトする。

### SSE バイトバッファ

`_handle_chat_stream()` の SSE 読み取りループは `resp.read(4096)` でバイト列を取得し、
バイトバッファ (`bbuf = b""`) に蓄積して `b"\n"` 単位でフレームを切り出す。
decode はフレーム（行）単位で行うため、マルチバイト UTF-8 文字が 4096B 境界を
跨いでも文字化けしない。SSE の `event:` / `id:` / `:comment` は明示的に `continue`
してスキップする (`data:` のみ処理する)。

### クライアント切断ハンドリング

ストリーミング中のクライアント切断を `OSError.errno` で判定する:

```python
_CLIENT_DISCONNECT_ERRNOS = frozenset({
    errno.EPIPE,        # BrokenPipeError (Linux/macOS)
    errno.ECONNRESET,   # ConnectionResetError
    errno.ECONNABORTED, # Solaris: ConnectionResetError の代わりに届く
    errno.ETIMEDOUT,    # クライアントタイムアウト
    errno.ENOTCONN,     # Solaris keepalive 後の未接続ソケット
})
```

上記 errno に合致する `OSError` はクライアント切断として処理し (`client_disconnected = True`)、
`conn.close()` で即座にバックエンド接続を閉じる。それ以外の `OSError` は再 raise する。

### エラー変換 (`_extract_backend_error`)

バックエンド (OpenAI 互換) のエラーレスポンスを Ollama 互換文字列に変換する。

| バックエンドエラー | Ollama 互換文字列 |
|---|---|
| `{"error": {"code": "model_not_found"}}` または HTTP 404 | `"model 'x' not found, try pulling it first"` |
| `{"error": {"message": "...", "type": "..."}}` | `"message (type: T)"` |
| `{"error": "string"}` | そのまま |
| 非 JSON body | バイト列を文字列化 |

### アクセスログ制御

`LOG_LEVEL=WARNING` 以上でアクセスログを抑制、`INFO` 以下では stderr に出力する。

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
