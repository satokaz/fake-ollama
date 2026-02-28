# fake-ollama

"A Pure Python Ollama-native compatible API proxy for the Ollama-less."

**Ollama doesn't run on Solaris**

Pure Python. Zero dependencies. Responds on `localhost:11434` just like real Ollama, with automatic backend detection.  
Auto-switches between OpenAI-compatible conversion mode (LiteLLM, etc.) and Ollama native passthrough mode.

/ **Built with vibe coding**

---

**Ollama は Solaris で動かない**  

Pure Python。依存ゼロ。`localhost:11434` で本物と同じように応答しながら、バックエンドを自動判定して動作する。  
OpenAI 互換バックエンド（LiteLLM など）への変換モードと、Ollama ネイティブサーバーへのパススルーモードを自動切り替え  

> **vibe coding で作られました** 
---

## 背景 — なぜ作ったか

**Solaris 11.4** で [vibe-local](https://github.com/ochyai/vibe-local) を動かしたかった。

vibe-local を見習って、stdlib のみの Python スクリプトとして実装してもらった。

- `localhost:11434` で本物の Ollama のように振る舞う
- vibe-coder.py が送る Ollama Native API をそのまま受け取る
- バックエンドを起動時に自動判定し、2 つのモードで動作する:
  - **OpenAI 互換変換モード**: リクエストを OpenAI API 形式に変換して LiteLLM などへ転送
  - **Ollama パススルーモード**: バックエンドが Ollama ネイティブサーバーなら変換せずそのまま転送

ストリーミングのツールコール (複数チャンク分割) も含め、変換は(たぶん)完全に透過的。

このファイルは Solaris 上での対応策として生まれたものだけど、コード自体には Solaris 固有の部分はないので、Ollama が動かないが Python が動くプラットフォームであれば、どれでも使えると思う。
また、Ollama 自体は動くが LLM モデルを配置できない環境や、リモートの Ollama サーバーを使いたい場合にもパススルーモードが役立つ。

---

## 仕組み

クライアントから見ると本物の Ollama そのもの。起動時にバックエンドを自動判定し、**OpenAI 互換変換モード**と **Ollama パススルーモード**を自動で切り替えます。

### OpenAI 互換変換モード（デフォルト）

Ollama Native API を受け取り、OpenAI API 形式に変換してバックエンドへ転送します。LiteLLM など OpenAI 互換バックエンドと組み合わせるときに使います。

```
┌─────────────────┐   Ollama native API   ┌──────────────────────────────────┐
│  vibe-coder.py  │ ─────────────────────▶│  fake-ollama.py  :11434          │
│    (client)     │                       │  ← Ollama↔OpenAI 変換              │
└─────────────────┘                       └──────────────┬───────────────────┘
                                                         │  OpenAI API (/v1/...)
                                                         ▼
                                          ┌──────────────────────────────────┐
                                          │   OpenAI 互換バックエンド           │
                                          │   (LiteLLM / vLLM / LM Studio)  │
                                          └──────────────────────────────────┘
```

### Ollama パススルーモード

`OPENAI_BASE_URL` が Ollama そのもの（例: `http://remote-ip:11434`）を指している場合、起動時に `/api/version` プローブで自動検出し、API 変換を一切行わずリクエスト/レスポンスをバイトのまま転送します。

```
┌─────────────────┐   Ollama native API   ┌──────────────────────────────────┐
│  vibe-coder.py  │ ─────────────────────▶│  fake-ollama.py  :11434          │
│    (client)     │                       │  ← バイト転送のみ (変換なし)         │
└─────────────────┘                       └──────────────┬───────────────────┘
                                                         │  Ollama native API
                                                         ▼
                                          ┌──────────────────────────────────┐
                                          │   Ollama ネイティブサーバー         │
                                          │   (例: http://remote:11434)      │
                                          └──────────────────────────────────┘
```

---

## 要件

Python と、話しかけられる OpenAI 互換バックエンドさえあれば OK です。

- Python 3.11 以降
- fake-ollamaから到達可能な OpenAI 互換バックエンド

---

## クイックスタート

`OPENAI_API_KEY` と `OPENAI_BASE_URL` を設定してサーバーを起動する (`/v1` は自動的に補完)

```bash
export OPENAI_API_KEY=your-api-key
export OPENAI_BASE_URL=http://your-backend-host:4000

python3 fake-ollama.py serve
```

デフォルトで `localhost:11434` でサーバーが起動する。

---

## CLI リファレンス

サブコマンド形式で操作する。`serve` がメインコマンドで、他は補助的な no-op またはバックエンド問い合わせのみ。

```
fake-ollama serve [--debug|--verbose|-v|--quiet|-q]   Ollama 互換 API サーバーを起動
fake-ollama pull <model>                              no-op（バックエンドにモデルがある前提）
fake-ollama list / ls                                 バックエンドのモデル一覧を表示
fake-ollama version / --version / -v                  バージョン文字列を表示
fake-ollama -h / --help                               ヘルプを表示（パススルーモード時は Ollama 互換形式）
```

---

## 環境変数

すべての環境変数はサーバー起動前に設定する。`OPENAI_API_KEY` と `OPENAI_BASE_URL` が最低限必要な設定。

| 変数 | デフォルト | 説明 |
|---|---|---|
| `OPENAI_API_KEY` | *(任意)* | バックエンドの API キー。設定されていれば `Authorization` ヘッダを付与（Ollama パススルーモードでは不要） |
| `OPENAI_BASE_URL` | `http://localhost:4000` | バックエンドの URL。`/v1` で終わらない場合は自動補完 |
| `OLLAMA_HOST` | `localhost` | このサーバーのバインドホスト名。`http://` プレフィックスとポートは自動除去 |
| `OLLAMA_PORT` | `11434` | このサーバーのバインドポート |
| `LOG_LEVEL` | `INFO` | ログ詳細度: `DEBUG` / `INFO` / `WARNING` / `ERROR` |
| `POOL_SIZE` | `8` | バックエンド接続プールサイズ兼最大同時スレッド数 |

---

## 実装される Ollama API エンドポイント

Native Ollama API を提供します。**Ollama パススルーモード**ではすべてのエンドポイントがそのまま転送されます。**OpenAI 互換変換モード**では変換を行い、「Not Implemented」と記載のエンドポイントは即座に成功レスポンスを返します。

| メソッド | パス | OpenAI 変換モード | Ollama パススルーモード |
|---|---|---|---|
| `GET` | `/api/version` | `{"version": "0.5.0"}` を返す | `/api/version` を転送 |
| `GET` | `/api/tags` | `/v1/models` 経由でモデル一覧を取得 | `/api/tags` を転送 |
| `GET` | `/api/ps` | 501 Not Implemented | `/api/ps` を転送 |
| `POST` | `/api/chat` | Ollama↔OpenAI 変換（ストリーミング・ツールコール対応） | `/api/chat` を転送 |
| `POST` | `/api/generate` | 501 Not Implemented | `/api/generate` を転送 |
| `POST` | `/api/tokenize` | `/v1/tokenize` に委譲、非対応時は `len(text) // 4` で近似 | `/api/tokenize` を転送 |
| `POST` | `/api/show` | 501 Not Implemented | `/api/show` を転送 |
| `POST` | `/api/pull` | 501 Not Implemented | `/api/pull` を転送 |
| `POST` | `/api/push` | 501 Not Implemented | `/api/push` を転送 |
| `POST` | `/api/create` | 501 Not Implemented | `/api/create` を転送 |
| `POST` | `/api/copy` | 501 Not Implemented | `/api/copy` を転送 |
| `POST` | `/api/embed` | `/v1/embeddings` 経由でエンベディング取得（Ollama ≥ 0.4） | `/api/embed` を転送 |
| `POST` | `/api/embeddings` | `/v1/embeddings` 経由でエンベディング取得（旧形式） | `/api/embeddings` を転送 |
| `DELETE` | `/api/delete` | 501 Not Implemented | `/api/delete` を転送 |

---

## テストの実行

`pytest` を使って手軽にテストできます。バックエンドがなくても E2E テスト以外はすべて実行できるので、気軽に試してみてください。

```bash
# リポジトリルートから
pytest tests/

# ライブバックエンドが必要な E2E テストをスキップ
pytest tests/ -k "not e2e"
```

ユニットテスト 108 件、E2E テスト 4 件（バックエンド未接続時は自動スキップ）。

curl でエンドポイントを手動確認したい場合は `test_api_curl.sh` も使えます:

```bash
# fake-ollama serve を起動した状態で実行
bash tests/test_api_curl.sh               # localhost:11434
bash tests/test_api_curl.sh 11434 qwen3:8b  # ポート + モデル指定
```

---
---

## ライセンス

MIT License - 詳細は LICENSE を参照。

