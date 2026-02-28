# fake-ollama Changelog

fake-ollama の変更記録。

---

## v0.9.2 — `-h` パススルーヘルプ改善

### 概要

`fake-ollama -h` をパススルーモードで実行した際に表示されるヘルプを改善。
バックエンドが実際の Ollama かどうかを自動検出し、未実装の CLI コマンドには
`(Not implemented)` ラベルを付与して一目で判別できるようにした。

### 変更内容

**`_probe_ollama_version_for_help(timeout=2)` を追加**

2 秒のタイムアウトでバックエンドの `/api/version` をプローブし、
Ollama であればバージョン文字列を返す。未起動 / OpenAI 互換の場合は `None`。

**`main()` の `-h` ブロックを改修**

- Ollama バックエンド検出時: `fake-ollama [passthrough → Ollama X.Y.Z]` ヘッダー +
  Ollama 互換の完全なヘルプを表示。未実装コマンドを `(Not implemented)` でマーク:
  `create` / `show` / `run` / `stop` / `push` / `ps` / `cp` / `rm` / `help`
- バックエンド未起動 / OpenAI モードの場合: 従来のコンパクトなヘルプを表示。

### 表示例 (Ollama パススルーモード)

```
fake-ollama [passthrough → Ollama 0.17.4]
Large language model runner

Usage:
  ollama [flags]
  ollama [command]

Available Commands:
  serve       Start Ollama
  create      Create a model                    (Not implemented)
  show        Show information for a model      (Not implemented)
  run         Run a model                       (Not implemented)
  stop        Stop a running model              (Not implemented)
  pull        Pull a model from a registry
  push        Push a model to a registry        (Not implemented)
  list        List models
  ps          List running models               (Not implemented)
  cp          Copy a model                      (Not implemented)
  rm          Remove a model                    (Not implemented)
  help        Help about any command            (Not implemented)

Flags:
  -h, --help      help for ollama
  -v, --version   Show version information
```

---

## v0.9.1 — Ollama ネイティブパススルーモード + 追加エンドポイント

### 概要

`OPENAI_BASE_URL` が Ollama ネイティブサーバーを指している場合、起動時に `/api/version`
プローブで自動検出し、API 変換を一切行わずリクエスト/レスポンスをバイトのまま転送する
パススルーモードを追加。同時に未実装だったエンドポイントを多数追加。

### 変更内容

**Ollama パススルーモード**

- `_detect_backend_type()`: 起動時に `/api/version` プローブ。`version` キーがあれば `"ollama"` を返す
- `_is_ollama_backend: bool`: グローバルフラグ。パススルー中は `_BACKEND_HTTP_PREFIX = ""`
- `_backend_request_raw()` / `_backend_stream_raw()`: JSON 変換なしのバイト転送
- `_handle_passthrough_post/stream/get/delete()`: パススルーハンドラー群

**新規エンドポイント (OpenAI 変換モードでは 501)**

| エンドポイント | パススルー動作 |
|---|---|
| `GET /api/ps` | 転送 |
| `POST /api/generate` | stream フィールドに応じて転送 |
| `POST /api/show` | 転送 |
| `POST /api/push` | stream フィールドに応じて転送 |
| `POST /api/create` | stream フィールドに応じて転送 |
| `POST /api/copy` | 転送 |
| `DELETE /api/delete` | 転送 (OpenAI モードでは no-op) |

**テスト**

`tests/test_api_curl.sh` を追加。全エンドポイントを curl で手動検証できる。

---

## v0.9.0 — BACKEND_BASE /v1 二重付与バグ修正

### 背景

`BACKEND_BASE = f"{OPENAI_BASE_URL}/v1"` は `OPENAI_BASE_URL` が既に `/v1` で終わる場合に  
`/v1/v1/chat/completions` を生成し、全リクエストが 404 になる。  
`OPENAI_BASE_URL=https://api.openai.com/v1` (OpenAI 直接接続) や  
`OPENAI_BASE_URL=http://host:8000/v1` (vLLM 標準設定) で再現する。

### 修正

```python
# 変更前
BACKEND_BASE = f"{OPENAI_BASE_URL}/v1"

# 変更後 — /v1 で終わる場合は付与しない
BACKEND_BASE = OPENAI_BASE_URL if OPENAI_BASE_URL.endswith("/v1") else f"{OPENAI_BASE_URL}/v1"
```

### 影響範囲

| `OPENAI_BASE_URL` | 変更前 `BACKEND_BASE` | 変更後 `BACKEND_BASE` |
|---|---|---|
| `http://localhost:4000` (LiteLLM デフォルト) | `http://localhost:4000/v1` ✅ | `http://localhost:4000/v1` ✅ |
| `https://api.openai.com/v1` | `https://api.openai.com/v1/v1` ❌ | `https://api.openai.com/v1` ✅ |
| `http://host:8000/v1` (vLLM) | `http://host:8000/v1/v1` ❌ | `http://host:8000/v1` ✅ |

### テスト

`TestConnectionTimeout` に 4 テスト追加 (96 passed, 4 deselected):
- `test_backend_base_without_v1_suffix` — `/v1` なし URL には付与する
- `test_backend_base_with_v1_suffix_no_double` — `/v1` あり URL には付与しない
- `test_backend_base_vllm_url` — vLLM 標準 URL で二重付与しない
- `test_backend_base_trailing_slash_stripped` — 末尾スラッシュ付きでも正常動作

---

## v0.8.1 — POOL_SIZE 環境変数による単一ノブ設計

### 背景

`_POOL_SIZE = 8` はソースコードに固定値で書かれており、調整にはソース編集が必要だった。  
また `_MAX_THREADS = _POOL_SIZE` はコメントによる規約でのみ結合されており、
誤って `_MAX_THREADS` を個別に変更すると整合性が崩れる危険があった。

### 修正

```python
# 変更前
_POOL_SIZE = 8
_MAX_THREADS = _POOL_SIZE  # コメントでのみ結合

# 変更後
_POOL_SIZE: int = int(os.environ.get("POOL_SIZE", "8"))  # 調整ノブ
_MAX_THREADS: int = _POOL_SIZE  # 常に派生 = 乖離不可能
```

`POOL_SIZE` 環境変数を変えると `_POOL_SIZE` と `_MAX_THREADS` の両方が追従し、
整合性がコードで保証される。

### 単一ノブ設計の理由

`_MAX_THREADS > _POOL_SIZE` にした場合の問題:
- 超過スレッドはプールから接続を取得できず、毎回新規 TCP 接続を作成する  
- 毎回 close → TIME_WAIT が Solaris で蓄積する

`POOL_SIZE` 一つで両値を制御することで、この乖離が構造的に不可能になる。

### テスト

`TestConnectionTimeout` に 3 件追加 (計 8 件):
- `test_pool_size_default`: デフォルト値 8 を確認
- `test_pool_size_and_max_threads_always_equal`: `_MAX_THREADS == _POOL_SIZE` を確認
- `test_pool_size_env_var`: `POOL_SIZE=4` 環境変数でモジュール再ロード → 両値が 4 になることを確認

**92 passed, 4 deselected**

---

## v0.8.0 — バックエンド接続タイムアウト分離

### 背景

`_ConnectionPool._make()` は `timeout=300` でコネクションを生成していた。  
この値は connect と per-recv の両方に適用されるため、2 つの問題があった:

1. **connect 300s**: バックエンドが unreachable (firewall drop) の場合、TCP connect が 300s ブロック。  
   リトライ1回を含めると最大 600s スレッドを占有。_MAX_THREADS=8 が全て詰まりうる。
2. **SSE per-recv 300s**: LLM 推論中に backend が silent-hang した場合、5分間ハングを検出できない。

### 修正

| 定数 | 値 | 用途 |
|------|-----|------|
| `_CONNECT_TIMEOUT` | `10`s | TCP connect + 非ストリーミング reads (model list, tokenize, embed 等) |
| `_STREAM_TIMEOUT` | `120`s | SSE per-recv タイムアウト (LLM 推論待ち) |

変更内容:
- `_ConnectionPool._make()`: `timeout=_CONNECT_TIMEOUT` (10s) でコネクション生成
- `_backend_stream()`: `conn.getresponse()` 後に `conn.sock.settimeout(_STREAM_TIMEOUT)` を設定。接続後に per-recv タイムアウトを 120s へ延長
- `_ConnectionPool.release()`: プール返却時に `conn.sock.settimeout(_CONNECT_TIMEOUT)` でリセット。streaming で延長されたタイムアウトが次の非ストリーミングリクエストに残らないようにする
- モジュール docstring: "Timeout policy" セクション追加

### tests/test_fake_ollama.py

| 追加テスト (TestConnectionTimeout) | 内容 |
|---|---|
| `test_constants_values` | `_CONNECT_TIMEOUT==10`, `_STREAM_TIMEOUT==120` を確認 |
| `test_make_uses_connect_timeout` | `_make()` の `conn.timeout` が `_CONNECT_TIMEOUT` |
| `test_backend_stream_extends_timeout_on_sock` | `_backend_stream()` が接続後に `sock.settimeout(_STREAM_TIMEOUT)` を呼ぶ |
| `test_release_resets_timeout_to_connect_timeout` | `release()` が `sock.settimeout(_CONNECT_TIMEOUT)` を呼ぶ |
| `test_release_closes_if_settimeout_fails` | `sock.settimeout()` が OSError → `conn.close()` で破棄 |

### テスト

```
89 passed, 4 deselected (e2e)
```

---

## v0.7.1 — SSE 非 `data:` フィールドの明示スキップ

### 背景

SSE 仕様（RFC 8895）では `data:` 以外に `event:` / `id:` / `:` (コメント) フィールドが存在する。  
旧コードは `if line.startswith("data:"):` に合致しない行を `else: payload = line` で  
そのまま `json.loads()` に渡し、`JSONDecodeError` の例外で「たまたま」スキップしていた。  
`[DONE]` が `data:` プレフィックスなしで届いた場合（仕様外だが防衛的に考慮）には  
誤って done ロジックをトリガーする可能性があった。

### 修正

| 変更 | 内容 |
|------|------|
| `else: payload = line` を削除 | `data:` 以外の行は `continue` で明示スキップ。`event:` / `id:` / `:comment` が来ても壊れない |
| コード内コメント追加 | 「Ollama は data: のみ使用するが将来 event: が追加されても安全」の意図を明記 |

### tests/test_fake_ollama.py

| 追加テスト | 内容 |
|---|---|
| `TestHandleChatStreamOSError.test_sse_event_and_id_lines_are_ignored` | `event: message` と `id: 1` が SSE ストリームに混在しても `data:` 行のみ処理され、content とusage が正しく届くことを検証 |

### テスト

84 passed, 4 deselected (e2e)

---

## v0.7.0 — SSE バイトバッファ修正・OSError errno フィルタ

### 背景

前回の v0.5.0 で SSE 読み込みを `read(4096)` + 文字列バッファに変更したが、  
2 つの問題が残っていた。

1. **UTF-8 文字化けバグ**: `buf = ""` (str バッファ) に `raw.decode(errors="replace")` を都度連結しているため、  
   日本語などのマルチバイト文字が 4096 バイトチャンク境界を跨ぐと `\ufffd` (replacement character) に化ける。  
   LLM の応答に日本語が含まれる場合に無音で発生する。

2. **Solaris 非互換の切断検出**: `except (BrokenPipeError, ConnectionResetError)` のみ捕捉していたが、  
   Solaris では `ECONNABORTED` / `ENOTCONN` が素の `OSError` で届くため切断を検出できなかった。

### 根本原因

| # | 問題点 | 原因 |
|---|--------|------|
| 2 | バッファを str 型で保持 | `raw.decode()` をチャンク単位で実行 → マルチバイト字の内部でデコードが走る |
| 6 | Solaris 切断検出漏れ | `BrokenPipeError` / `ConnectionResetError` 以外の errno で届く切断を捕捉しない |

### fake-ollama.py

| 変更 | 内容 |
|---|---|
| `import errno` 追加 | errno 定数を使うため |
| `_CLIENT_DISCONNECT_ERRNOS` 定数追加 | `EPIPE` / `ECONNRESET` / `ECONNABORTED` / `ETIMEDOUT` / `ENOTCONN` を列挙。Solaris で素の `OSError` に包まれる errno を網羅 |
| `_handle_chat_stream()` SSE バッファを `b""` (bytes) に変更 | `bbuf = b""` で蓄積 → `b"\n"` でバイト分割 → **行単位**で `decode("utf-8", errors="replace")` を実行。マルチバイト文字がチャンク境界を跨いでも文字化けしない |
| コメント更新 | バイトバッファの理由と decode タイミングを明記 |
| `except (BrokenPipeError, ConnectionResetError)` → `except OSError as _e` + errno フィルタ | `_e.errno not in _CLIENT_DISCONNECT_ERRNOS` の場合のみ re-raise。Solaris の `ECONNABORTED` / `ENOTCONN` も切断として処理する |
| コメント更新 (切断 except) | Solaris での OSError サブクラス到達経路を説明 |

### tests/test_fake_ollama.py

| 追加テスト | 内容 |
|---|---|
| `TestHandleChatStreamOSError.test_client_disconnect_errnos_covers_solaris` | `_CLIENT_DISCONNECT_ERRNOS` が Solaris 固有 errno を含むことを検証 |
| `TestHandleChatStreamOSError.test_oserror_epipe_closes_conn` | `OSError(EPIPE)` → `conn.close()` が呼ばれることを検証 |
| `TestHandleChatStreamOSError.test_oserror_econnaborted_closes_conn` | `OSError(ECONNABORTED)` → `conn.close()` が呼ばれることを検証 |
| `TestHandleChatStreamOSError.test_oserror_unknown_is_reraised` | 無関係な `OSError(ENOSPC)` は re-raise されることを検証 |
| `TestHandleChatStreamByteBuffer.test_multibyte_content_split_across_read_chunks` | `read()` チャンク境界が「こんにちは」の内部 (`e3 81 \| 93...`) に来ても `\ufffd` 文字化けせずに届くことを検証 |

---

## v0.6.2 — ストリーミング usage 伝播

### 背景

ストリーミング応答の done sentinel で `prompt_eval_count` / `eval_count` が常に 0 を返す問題。  
rate control / cost estimation / context overflow 診断などに正確なトークン数が必要なため修正。

### 根本原因 (3点)

1. `_ollama_payload_to_openai()` が `stream_options: {"include_usage": true}` を送らなかったため、OpenAI がストリーミング中 usage を送信しなかった
2. OpenAI 本家は usage を finish_reason チャンクとは**別の後続チャンク**で送る。従来の実装は finish_reason 到着時点で即 done sentinel を送信していたため、後続 usage チャンクを取りこぼしていた
3. `[DONE]` フォールバックがハードコードで 0 を返していた

### fake-ollama.py

| 変更 | 内容 |
|---|---|
| `_ollama_payload_to_openai()` — `stream_options` 追加 | `stream=True` の場合のみ `stream_options: {"include_usage": True}` を付与。非対応バックエンドはこのフィールドを無視するため安全 |
| `_handle_chat_stream()` — `accumulated_usage` 導入 | 全 SSE チャンクを走査し `usage` フィールドがあれば `accumulated_usage` に蓄積 |
| `_handle_chat_stream()` — `pending_done_data` 導入 | merger が done sentinel を返しても即送信せず `pending_done_data` にバッファリング。`[DONE]` 到着後に `accumulated_usage` で上書きしてから送信 |
| `[DONE]` フォールバック修正 | ハードコード 0 を廃止し、`accumulated_usage` で上書きする汎用ロジックに統一 |

### tests/test_fake_ollama.py

| 変更 | 内容 |
|---|---|
| `TestOllamaPayloadToOpenai.test_stream_options_added_for_streaming` 追加 | `stream=True` 時に `stream_options.include_usage` が付与されることを検証 |
| `TestOllamaPayloadToOpenai.test_stream_options_not_added_for_nostream` 追加 | `stream=False` 時に `stream_options` が付与されないことを検証 |
| `TestHTTPChat.test_post_api_chat_stream_content` — usage アサーション追加 | `done_chunks[0].prompt_eval_count == 1`, `eval_count == 2` を検証 |
| `TestHTTPChat.test_post_api_chat_stream_usage_from_trailing_chunk` 追加 | usage が finish_reason チャンクとは別の後続チャンクで届く OpenAI 本家の挙動を再現し、正しく反映されることを検証 |
| `TestHTTPChat.test_post_api_chat_stream_tool_calls` — `done_reason` アサーション追加 | `done_reason == "tool_calls"` を検証 |

### テスト

78 passed, 4 deselected (e2e)

---

## v0.6.1 — `done_reason` 伝播

### fake-ollama.py

| 変更 | 内容 |
|---|---|
| `_ToolCallMerger.feed()` done sentinel に `done_reason` 追加 | `finish_reason` を `"stop"` / `"tool_calls"` / `"length"` に正規化して `done_reason` として出力。未知値は `"stop"` にフォールバック |
| `_handle_chat_stream()` `[DONE]` フォールバックに `done_reason` 追加 | `merger` が done sentinel を出し損ねた場合の安全網として `"done_reason": "stop"` を付与 |
| `_openai_response_to_ollama()` 非ストリーミングに `done_reason` 追加 | `choices[0].finish_reason` を正規化して `done_reason` として返す。未知値・`None` は `"stop"` にフォールバック |

### tests/test_fake_ollama.py

| 変更 | 内容 |
|---|---|
| `TestOpenaiResponseToOllama` — `done_reason` 検証を既存テストに追加 | `test_simple_content` に `done_reason == "stop"` アサーション追加 |
| `test_finish_reason_tool_calls` 追加 | `finish_reason=tool_calls` が `done_reason` に正しく伝播することを検証 |
| `test_finish_reason_length` 追加 | `finish_reason=length` が `done_reason` に伝播することを検証 |
| `test_finish_reason_unknown_falls_back_to_stop` 追加 | `content_filter` 等の未知値が `"stop"` にフォールバックすることを検証 |
| `test_finish_reason_none_falls_back_to_stop` 追加 | `finish_reason` 欠損時に `"stop"` にフォールバックすることを検証 |
| `TestToolCallMerger` — `done_reason` 検証を追加 | `test_tool_call_fragments_merged_on_finish` / `test_finish_without_tool_calls_emits_only_done` に `done_reason` アサーション追加 |
| `test_finish_reason_length_propagated` 追加 | ストリーミング時の `length` 伝播を検証 |
| `test_unknown_finish_reason_falls_back_to_stop` 追加 | ストリーミング時の未知値フォールバックを検証 |

### テスト

75 passed, 4 deselected (e2e)

---

## v0.6.0 — エラー整形 (`_extract_backend_error`)

### fake-ollama.py

| 変更 | 内容 |
|---|---|
| `import re` 追加 | `_extract_backend_error()` の正規表現使用に必要 |
| `_extract_backend_error(status, body_bytes) -> str` 追加 | OpenAI 互換エラーボディ (`{"error": {"message": "...", "type": "...", "code": "..."}}`) を解析して Ollama ネイティブ形式の平文エラー文字列に変換。`code == "model_not_found"` または HTTP 404 の場合は `"model 'xxx' not found, try pulling it first"` 形式に整形。非標準 `type` は補足として末尾に付与。JSON 非対応ボディはそのまま文字列化 |
| エラー送出箇所 6か所を `_extract_backend_error()` に統一 | `body.decode(errors="replace")` による raw JSON 送出を廃止 |

### tests/test_fake_ollama.py

| 変更 | 内容 |
|---|---|
| `TestExtractBackendError` クラス追加 (8テスト) | `_extract_backend_error()` の各パターンを網羅 |

### テスト

69 passed, 4 deselected (e2e)

---

## v0.5.1 — ストリーミング堅牢化・tokenize バックエンド委譲

### fake-ollama.py

| 変更 | 内容 |
|---|---|
| `import select` 追加 | `_is_alive()` の `select()` 使用に必要 |
| `_is_alive()` を `select()` ベースに書き換え | `setblocking(False)` による socket 状態変更を廃止。`select.select([conn.sock], [], [], 0)` でソケット読み取り可能状態を無破壊に観察し FIN/RST を検出。将来の async 化やスレッド競合に対して安全 |
| `_tokenize_backend_unsupported` グローバルフラグ追加 | バックエンドが `/tokenize` に対応しているか記録する warn-once フラグ |
| `_handle_tokenize()` をバックエンド委譲 + フォールバックに書き換え | ① バックエンドに `POST /tokenize` を委譲（正確なトークン数）。② 404 等の非対応時に WARNING を1回だけ出力して `len(text)//4` 近似値にフォールバック。③ フラグ立ち後は再試行不要なのでバックエンド呼び出しをスキップ |

### tests/test_fake_ollama.py

| 変更 | 内容 |
|---|---|
| `TestHTTPTokenize` を全面改修 | `mock.patch.object(fo, "_backend_request")` で実バックエンド接続を排除。テスト間のグローバルフラグ汚染防止のため `setup_method` / `teardown_method` で `fo._tokenize_backend_unsupported` をリセット |
| `test_post_api_tokenize_backend_delegation` 追加 | バックエンドが `{"tokens": [...]}` を返す場合にその結果をそのまま返すことを検証 |
| `test_post_api_tokenize_fallback_when_backend_returns_404` 追加 | バックエンドが 404 を返した場合のフォールバック動作とフラグ立ちを検証 |
| `test_post_api_tokenize_backend_called_only_once_on_failure` 追加 | フラグ立ち後はバックエンド呼び出しが行われない（warn-once）ことを検証 |

### テスト

61 passed, 4 deselected (e2e)

---

## v0.5.0 — SSE ストリーミング修正・BrokenPipe ハンドリング

### fake-ollama.py

| 変更 | 内容 |
|---|---|
| `_handle_chat_stream()` SSE 読み込みを `read(4096)` + バッファに書き換え | `for raw_line in resp:` イテレータはパケット分割時に途中で行が切れる場合があるため、`read(4096)` でバイト列を読み込み文字列バッファに蓄積し `\n` で手動分割する方式に変更 |
| BrokenPipe 時のバックエンド接続処理を修正 | `client_disconnected` フラグを導入。クライアント切断時は `conn.close()` を即座に呼び出し `resp.read()` によるドレイン（バックエンドタイムアウトまでスレッドがブロックする問題）を回避。正常完了時のみドレインしてプールに返却 |

### tests/test_fake_ollama.py

| 変更 | 内容 |
|---|---|
| `_FakeStreamResp` モックを `read(n)` ベースに書き換え | `__iter__` ベースから内部 `_pos` バッファ + `read(n)` メソッドに変更し、新しいストリーミング実装に対応 |

### テスト

48 passed, 4 deselected (e2e)

---

## v0.4.0 — コード品質改善

### fake-ollama.py

| 変更 | 内容 |
|---|---|
| `_ollama_messages_to_openai()` docstring 修正 | 「OpenAI→Ollama」と誤記していた方向説明を「Ollama native → OpenAI 変換」に統一 |
| ストリーミングレスポンスヘッダー追加 | `Cache-Control: no-cache` + `Connection: close` を明示。中間キャッシュ防止・EOF による終端検知を保証 |
| `do_DELETE()` を既知エンドポイントのみ許可 | `/api/delete` のみ 200、未知パスは 404 を返すよう厳格化 |
| `solaris-support/fake-ollama-design.md` 重複を削除 | `fake-ollama/fake-ollama-design.md` を正とし、上位ディレクトリの旧ファイルを削除 |

### tests/test_fake_ollama.py

| 変更 | 内容 |
|---|---|
| `_delete()` ヘルパー追加 | HTTP DELETE リクエスト用テストヘルパー |
| `test_delete_api_delete_returns_200` 追加 | `DELETE /api/delete` → 200 |
| `test_unknown_delete_returns_404` 追加 | 未知パスへの DELETE → 404 |

### テスト

58 passed, 4 skipped (E2E、バックエンド未接続時に自動スキップ)

---

## v0.3.0 — Environment Variable Cleanup + Debug Infrastructure

> **Unified configuration** — Replaced split `OPENAI_HOST`/`OPENAI_PORT`/`FAKE_OLLAMA_HOST`/`FAKE_OLLAMA_PORT` variables with a single `OPENAI_BASE_URL`. Also adds LOG_LEVEL support and log file output for fake-ollama.

### Changes

#### Environment Variable Consolidation

| Old | New |
|-----|-----|
| `OPENAI_HOST=http://...` + `OPENAI_PORT=4000` | `OPENAI_BASE_URL=http://...:4000` |
| `FAKE_OLLAMA_HOST` + `FAKE_OLLAMA_PORT` | removed |

**Config file (`~/.config/vibe-local/config`):**
```ini
OPENAI_API_KEY=sk-your-key
OPENAI_BASE_URL=http://192.168.100.169:4000
```

#### Debug Infrastructure

```bash
vibe-local --debug   # LOG_LEVEL=DEBUG で fake-ollama を起動
```

ログ出力先: `~/.local/state/vibe-local/fake-ollama.log`

#### Tool Call ID Recovery (fake-ollama OCI GenAI 対応)

OCI GenAI バックエンドで `tool_call_id` が不一致になる問題を修正。
2-pass アルゴリズムで assistant メッセージの `tool_calls.id` を自動補完。

詳細は [DEVNOTES.md](DEVNOTES.md) の Phase 6 を参照。

### Files Changed

- `fake-ollama.py` — `OPENAI_BASE_URL` で URL を完全指定

---

## v0.2.0 — Tool Call ID Recovery

fake-ollama の OCI GenAI 対応。詳細は [DEVNOTES.md](DEVNOTES.md) の Phase 5/6 を参照。

---

## v0.1.0 — 初期実装

- `fake-ollama.py` 実装 (Ollama API → OpenAI API proxy)
- `tests/test_fake_ollama.py` 66テスト
- Solaris インストール対応 (`install.sh`, `vibe-local.sh`)

詳細は [DEVNOTES.md](DEVNOTES.md) の Phase 1〜4 を参照。
