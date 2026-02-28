#!/usr/bin/env python3
"""
fake-ollama.py  —  Ollama CLI / HTTP API drop-in replacement

Solaris (and any platform without native Ollama binaries) で vibe-coder を動かすため
Ollama の CLI・HTTP API を模倣し、内部は OpenAI 互換バックエンドへプロキシする。

Usage (as CLI):
    fake-ollama serve          # Ollama HTTP API サーバー起動 (localhost:11434)
    fake-ollama pull <model>   # no-op (バックエンドにモデルがある前提)
    fake-ollama list           # インストール済みモデル一覧 (バックエンドへ委譲)
    fake-ollama --version      # バージョン表示
    fake-ollama version        # バージョン表示

Environment Variables:
    OPENAI_API_KEY       Backend API key (required)
    OPENAI_BASE_URL      Backend URL (default: http://localhost:4000; can be remote)
    OLLAMA_HOST          Bind host for this server (default: localhost)
    OLLAMA_PORT          Bind port for this server (default: 11434)
    LOG_LEVEL            Logging level (DEBUG/INFO/WARNING/ERROR; default: INFO)
    POOL_SIZE            Backend connection pool size = max concurrent threads (default: 8)
                         _MAX_THREADS is always derived from this value, so one variable
                         controls both limits consistently.

Concurrency model / 想定 QPS:
    クライアントは vibe-coder.py のみ。シングルユーザー開発ツール。

    ── 通常時 ──────────────────────────────────────────────────────────
    通常時  : 1 concurrent request  (逐次 LLM 呼び出し)

    ── SubAgent / 並列エージェント使用時 ───────────────────────────────
    vibe-coder.py の MultiAgentCoordinator は最大 4 SubAgent を並列起動する
    (MAX_PARALLEL = 4)。各 SubAgent は独立した agent loop を持ち、
    RAG バックグラウンドと chat で最大 2 接続を同時に使う。

    最悪ケース内訳:
      親エージェント         : 0  (thread.join() で SubAgent 完了待ち = LLM 呼ばない)
      SubAgent 4 × 各 2 接続 : 8
      合計上限               : 8 concurrent requests

    ハードリミット: _MAX_THREADS = _POOL_SIZE  (セマフォ強制; 超過時は即 503 を返す)
    デフォルト値 8 は最悪ケースに一致するため余裕はない。
    SubAgent 数を増やす場合は環境変数 POOL_SIZE で調整すること。
    _MAX_THREADS は常に _POOL_SIZE から派生するため、1 つのノブで整合性が保たれる。

    GIL と並行性:
      - ThreadingMixIn + GIL = 真の CPU 並列はないが、I/O 待ち中は GIL が解放されるため
        複数スレッドが実質的に並行動作できる。真の CPU 並列は不要—— LLM 推論はバックエンド側。
      - streaming は 1 リクエスト 1 スレッドを占有し続ける。
        最悪 8 ストリーム = 8 スレッド保持 —— ハードリミット内で許容範囲。

Performance notes:
    - HTTP server is multi-threaded (ThreadingMixIn, daemon_threads=True)
    - Backend connections are pooled (_ConnectionPool, up to 8 keep-alive connections)
    - Failed connections are retried once before returning 500
    - Access log is suppressed when LOG_LEVEL >= WARNING

Timeout policy:
    _CONNECT_TIMEOUT (10s)  — TCP connect + non-streaming reads (model list, tokenize, etc.)
                              If the backend host is unreachable (firewall drop), threads block at
                              connect() until timeout. Short connect timeout = fast failure.
    _STREAM_TIMEOUT  (120s) — per-recv during SSE streaming (set via sock.settimeout after connect).
                              LLM reasoning / long responses may produce no tokens for tens of
                              seconds; 120s balances hang-detection vs legitimate slow models.
    Pool release resets socket timeout to _CONNECT_TIMEOUT so pooled connections are not left
    in streaming-timeout state for subsequent non-streaming requests.

Ollama pass-through mode:
    OPENAI_BASE_URL が Ollama ネイティブサーバー (例: http://remote:11434) を指している場合、
    起動時に /api/version プローブを送り自動検出する。Ollama と判定された場合は
    OpenAI API 形式への変換を行わず、リクエスト/レスポンスをそのままバイト転送する。
    検出失敗時 (バックエンドが停止中・非 Ollama) は従来の OpenAI 互換変換モードで動作する。

    OPENAI_API_KEY は任意。設定されていれば Authorization ヘッダを付与する (LiteLLM 等向け)。
"""

import errno
import http.client
import json
import logging
import os
import queue
import re
import select
import socket
import sys
import threading
import time
import uuid
import urllib.parse
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn

# ─────────────────────────────────────────────
# 定数
# ─────────────────────────────────────────────

FAKE_VERSION = "0.5.0"           # detect_tool_streaming() が >=0.5 を要求

# ─────────────────────────────────────────────
# ロギング設定
# ─────────────────────────────────────────────

def _setup_logging(level: str | None = None) -> logging.Logger:
    """ロガーを初期化"""
    if level is None:
        level = os.environ.get("LOG_LEVEL", "INFO").upper()
    
    level_num = getattr(logging, level, logging.INFO)
    formatter = logging.Formatter(
        fmt="[%(asctime)s] [%(levelname)s] [fake-ollama] %(message)s",
        datefmt="%H:%M:%S"
    )
    
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(formatter)
    
    logger = logging.getLogger("fake_ollama")
    logger.setLevel(level_num)
    logger.handlers = [handler]
    return logger

logger = _setup_logging()

# ─────────────────────────────────────────────
# 環境変数
# ─────────────────────────────────────────────

OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
OPENAI_BASE_URL = os.environ.get("OPENAI_BASE_URL", "http://localhost:4000").rstrip("/")
LOG_LEVEL      = os.environ.get("LOG_LEVEL", "INFO").upper()

_OLLAMA_HOST_RAW = os.environ.get("OLLAMA_HOST", "localhost")
OLLAMA_HOST = _OLLAMA_HOST_RAW.removeprefix("https://").removeprefix("http://").split(":")[0]
OLLAMA_PORT = int(os.environ.get("OLLAMA_PORT", "11434"))

# OPENAI_BASE_URL が既に /v1 で終わる場合は付与しない。
# 例: https://api.openai.com/v1 → そのまま使用 (二重付与防止)
# 例: http://localhost:4000        → /v1 を付与
BACKEND_BASE = OPENAI_BASE_URL if OPENAI_BASE_URL.endswith("/v1") else f"{OPENAI_BASE_URL}/v1"

# ─────────────────────────────────────────────
# バックエンド接続プール
# ─────────────────────────────────────────────

_parsed_backend      = urllib.parse.urlparse(BACKEND_BASE)
_BACKEND_SCHEME      = _parsed_backend.scheme
_BACKEND_HOST        = _parsed_backend.hostname or "localhost"
_BACKEND_PORT        = _parsed_backend.port or (443 if _parsed_backend.scheme == "https" else 80)
_BACKEND_HTTP_PREFIX = _parsed_backend.path.rstrip("/")   # e.g., "/v1"

# コネクションプールサイズ兼スレッド上限。環境変数 POOL_SIZE で調整可能。
# _MAX_THREADS は常にここから派生させる（1ノブ設計 = 整合性保証）。
_POOL_SIZE: int = int(os.environ.get("POOL_SIZE", "8"))

# バックエンド接続タイムアウト
# connect + 非ストリーミング reads (モデル一覧・tokenize等) は短く失敗を速くする。
# SSE streaming の per-recv は LLM 推論時間に合わせて長くする。
_CONNECT_TIMEOUT: int = 10    # TCP connect 失敗検出 (秒)
_STREAM_TIMEOUT: int  = 120   # SSE per-recv タイムアウト (秒)

# スレッド上限 = コネクションプールサイズと常に一致させる。
# _POOL_SIZE から派生させることで、POOL_SIZE 環境変数 1 つで両者が整合する。
_MAX_THREADS: int = _POOL_SIZE

# サーバー受入前に上限を越えた接続を拒否するセマフォ。
_thread_semaphore = threading.Semaphore(_MAX_THREADS)

# クライアント切断を示す errno 集合 (Solaris 互換)。
# BrokenPipeError / ConnectionResetError は Python の OSError サブクラスだが、
# Solaris では ECONNABORTED / ENOTCONN が素の OSError で届くことがある。
_CLIENT_DISCONNECT_ERRNOS: frozenset = frozenset({
    errno.EPIPE,         # SIGPIPE — 受信側がソケットを閉じた (BrokenPipeError)
    errno.ECONNRESET,    # TCP RST — 接続が強制リセットされた (ConnectionResetError)
    errno.ECONNABORTED,  # TCP abort — Solaris で ConnectionResetError の代わりに届く
    errno.ETIMEDOUT,     # クライアントがタイムアウト
    errno.ENOTCONN,      # 未接続ソケットへの書き込み (Solaris keepalive 後)
})


class _ConnectionPool:
    """スレッドセーフな HTTP(S) コネクションプール。"""

    def __init__(self, size: int = _POOL_SIZE):
        self._q: queue.Queue = queue.Queue(maxsize=size)

    def _make(self) -> http.client.HTTPConnection:
        if _BACKEND_SCHEME == "https":
            return http.client.HTTPSConnection(_BACKEND_HOST, _BACKEND_PORT, timeout=_CONNECT_TIMEOUT)
        return http.client.HTTPConnection(_BACKEND_HOST, _BACKEND_PORT, timeout=_CONNECT_TIMEOUT)

    @staticmethod
    def _is_alive(conn: http.client.HTTPConnection) -> bool:
        """プールから取り出したコネクションがまだ使えるか確認する。
        select() でソケットの読み取り可能状態を観察し FIN/RST を検出する。
        setblocking() を呼ばないためソケット状態を変更せず、
        将来の async 化やスレッド競合にも安全。
        """
        if conn.sock is None:
            return False
        try:
            r, _, _ = select.select([conn.sock], [], [], 0)
            if not r:
                return True   # 読み取り可能データなし = FIN 未着 = 生存
            data = conn.sock.recv(1, socket.MSG_PEEK)
            return data != b""   # b"" = サーバーが FIN を送信済み
        except OSError:
            return False

    def acquire(self) -> http.client.HTTPConnection:
        while True:
            try:
                conn = self._q.get_nowait()
            except queue.Empty:
                return self._make()
            if _ConnectionPool._is_alive(conn):
                return conn
            conn.close()

    def release(self, conn: http.client.HTTPConnection) -> None:
        # ソケットタイムアウトを connect 用のデフォルト値に戻す。
        # SSE streaming 中に _STREAM_TIMEOUT へ延長した接続をプールに戻す際に
        # 次の非ストリーミングリクエストが長いタイムアウトのまま使われないようにする。
        if conn.sock is not None:
            try:
                conn.sock.settimeout(_CONNECT_TIMEOUT)
            except OSError:
                conn.close()
                return
        try:
            self._q.put_nowait(conn)
        except queue.Full:
            conn.close()


_conn_pool = _ConnectionPool()

# バックエンドが /tokenize に対応しているか（None=未確認, False=非対応）
_tokenize_backend_unsupported: bool = False

# バックエンドが Ollama ネイティブかどうか (cmd_serve() 内で検出して設定)
_is_ollama_backend: bool = False

# ─────────────────────────────────────────────
# ヘルパー関数
# ─────────────────────────────────────────────

def _extract_backend_error(status: int, body_bytes: bytes) -> str:
    """
    バックエンド（OpenAI 互換）のエラーレスポンスを Ollama native の
    エラー文字列に整形して返す。

    OpenAI 互換バックエンドは以下のような形式を返す:
      {"error": {"message": "...", "type": "...", "code": "model_not_found"}}
    Ollama native は単純な文字列を期待する:
      {"error": "model 'xxx' not found, try pulling it first"}

    変換ルール:
      1. JSON パースできない場合 → バイト列をそのまま文字列化
      2. error がすでに str → そのまま使用
      3. error が dict → message フィールドを抽出。code == model_not_found なら
         Ollama 互換メッセージに整形
      4. message フィールドが最上位にある場合 → それを使用
      5. 上記以外 → body 全体を文字列化（フォールバック）
    """
    try:
        data = json.loads(body_bytes)
    except (json.JSONDecodeError, ValueError):
        return body_bytes.decode(errors="replace")

    err = data.get("error")

    # パターン 1: error がすでに文字列（Ollama 自身や一部バックエンド）
    if isinstance(err, str):
        return err

    # パターン 2: error が OpenAI 形式の dict
    if isinstance(err, dict):
        code = err.get("code", "")
        message = err.get("message", "")
        # model_not_found は Ollama クライアントが pull 指示を出せるよう専用メッセージに
        if code == "model_not_found" or status == 404:
            # モデル名を message から抽出できる場合は埋め込む
            # 例: "The model `gpt-5` does not exist..."
            m = re.search(r'[`\'"]([^`\'"]+)[`\'"]', message)
            model_name = m.group(1) if m else "unknown"
            return f"model '{model_name}' not found, try pulling it first"
        if message:
            # type があれば補足情報として付与
            err_type = err.get("type", "")
            if err_type and err_type != "invalid_request_error":
                return f"{message} (type: {err_type})"
            return message
        # message なし → dict 全体を文字列化
        return json.dumps(err)

    # パターン 3: 最上位に message フィールド
    if isinstance(data.get("message"), str):
        return data["message"]

    # フォールバック: body 全体を文字列化
    return body_bytes.decode(errors="replace")


def _backend_request(method: str, path: str, body: dict | None = None) -> tuple[int, bytes]:
    """バックエンドへ HTTP リクエストを送り (status, body_bytes) を返す。コネクションはプール経由で再利用。"""
    http_path = _BACKEND_HTTP_PREFIX + path
    data = json.dumps(body).encode() if body is not None else None
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {OPENAI_API_KEY}",
    }

    logger.debug(f"Backend request: {method} {http_path}")

    last_err: Exception | None = None
    for attempt in range(2):
        conn = _conn_pool.acquire()
        try:
            conn.request(method, http_path, body=data, headers=headers)
            resp = conn.getresponse()
            status = resp.status
            body_bytes = resp.read()
            logger.debug(f"Backend response: {status} ({len(body_bytes)} bytes)")
            if not resp.will_close:
                _conn_pool.release(conn)
            else:
                conn.close()
            return status, body_bytes
        except (http.client.HTTPException, OSError) as e:
            conn.close()
            last_err = e
            logger.debug(f"Backend request attempt {attempt + 1} failed: {e}")
            if attempt == 0:
                continue
            break

    logger.error(f"Backend connection failed: {last_err}")
    return 500, json.dumps({"error": str(last_err)}).encode()


def _backend_stream(
    method: str, path: str, body: dict
) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
    """
    コネクションプールからコネクションを取得しリクエストを送信、(conn, response) を返す。
    呼び出し元はレスポンス読了後に conn を _conn_pool.release() するか、
    エラー時は conn.close() する責任を持つ。接続失敗時は OSError を送出する。
    """
    http_path = _BACKEND_HTTP_PREFIX + path
    data = json.dumps(body).encode()
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {OPENAI_API_KEY}",
    }

    last_err: Exception | None = None
    for attempt in range(2):
        conn = _conn_pool.acquire()
        try:
            conn.request(method, http_path, body=data, headers=headers)
            resp = conn.getresponse()
            # TCP 接続確立済み。SSE per-recv タイムアウトを延長する。
            # connect 時の _CONNECT_TIMEOUT (10s) はここまでに使われたため、
            # 以降の resp.read(4096) には LLM 推論を許容する _STREAM_TIMEOUT を設定する。
            if conn.sock is not None:
                conn.sock.settimeout(_STREAM_TIMEOUT)
            return conn, resp
        except (http.client.HTTPException, OSError) as e:
            conn.close()
            last_err = e
            if attempt == 0:
                continue
            break

    raise OSError(f"Backend connection failed: {last_err}") from last_err


def _detect_backend_type() -> str:
    """
    バックエンドが Ollama ネイティブかどうかを /api/version プローブで判定する。

    - 200 かつ JSON に "version" キーがあれば "ollama" を返す
    - 接続失敗・非 Ollama レスポンスは "openai" を返す（警告ログ付き）

    _BACKEND_HTTP_PREFIX (=/v1) を使わず直接 /api/version を叩く点に注意。
    """
    try:
        if _BACKEND_SCHEME == "https":
            conn = http.client.HTTPSConnection(_BACKEND_HOST, _BACKEND_PORT, timeout=_CONNECT_TIMEOUT)
        else:
            conn = http.client.HTTPConnection(_BACKEND_HOST, _BACKEND_PORT, timeout=_CONNECT_TIMEOUT)
        conn.request("GET", "/api/version")
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        if resp.status == 200:
            try:
                data = json.loads(body)
                if "version" in data:
                    logger.info(f"Backend detected as Ollama (version={data['version']})")
                    return "ollama"
            except (json.JSONDecodeError, ValueError):
                pass
        logger.info(f"Backend responded but does not appear to be Ollama (status={resp.status})")
    except OSError as e:
        logger.warning(f"Backend probe failed ({e}) — assuming OpenAI-compatible mode")
    return "openai"


def _backend_request_raw(
    method: str, path: str, raw_body: bytes | None = None, *, inference: bool = False
) -> tuple[int, bytes]:
    """バックエンドへ HTTP リクエストを送り (status, body_bytes) を返す。raw bytes 版。
    OpenAI API → Ollama 変換を一切行わず、raw_body をそのまま転送する。
    inference=True のとき、リクエスト送信後のソケットタイムアウトを _STREAM_TIMEOUT に延長する
    (LLM 非ストリーミング推論は応答まで時間がかかるため)。"""
    http_path = _BACKEND_HTTP_PREFIX + path
    headers: dict = {}
    if raw_body is not None:
        headers["Content-Type"] = "application/json"
    if OPENAI_API_KEY:
        headers["Authorization"] = f"Bearer {OPENAI_API_KEY}"

    logger.debug(f"Backend raw request: {method} {http_path} inference={inference}")

    last_err: Exception | None = None
    for attempt in range(2):
        conn = _conn_pool.acquire()
        try:
            conn.request(method, http_path, body=raw_body, headers=headers)
            # LLM 推論は応答まで数十秒かかる。リクエスト送信後にタイムアウトを延長する。
            if inference and conn.sock is not None:
                conn.sock.settimeout(_STREAM_TIMEOUT)
            resp = conn.getresponse()
            status = resp.status
            body_bytes = resp.read()
            logger.debug(f"Backend raw response: {status} ({len(body_bytes)} bytes)")
            if not resp.will_close:
                _conn_pool.release(conn)
            else:
                conn.close()
            return status, body_bytes
        except (http.client.HTTPException, OSError) as e:
            conn.close()
            last_err = e
            logger.debug(f"Backend raw request attempt {attempt + 1} failed: {e}")
            if attempt == 0:
                continue
            break

    logger.error(f"Backend raw connection failed: {last_err}")
    return 500, json.dumps({"error": str(last_err)}).encode()


def _backend_stream_raw(
    path: str, raw_body: bytes
) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
    """
    raw bytes をバックエンドへ POST し (conn, response) を返す。
    Ollama パススルーモード用。呼び出し元は conn を release() または close() する責任を持つ。
    """
    http_path = _BACKEND_HTTP_PREFIX + path
    headers: dict = {"Content-Type": "application/json"}
    if OPENAI_API_KEY:
        headers["Authorization"] = f"Bearer {OPENAI_API_KEY}"

    last_err: Exception | None = None
    for attempt in range(2):
        conn = _conn_pool.acquire()
        try:
            conn.request("POST", http_path, body=raw_body, headers=headers)
            resp = conn.getresponse()
            if conn.sock is not None:
                conn.sock.settimeout(_STREAM_TIMEOUT)
            return conn, resp
        except (http.client.HTTPException, OSError) as e:
            conn.close()
            last_err = e
            if attempt == 0:
                continue
            break

    raise OSError(f"Backend raw connection failed: {last_err}") from last_err


def _ollama_messages_to_openai(messages: list) -> list:
    """
    Ollama native メッセージリスト → OpenAI messages 形式に変換する。
    - assistant.tool_calls の arguments を dict → JSON 文字列に変換
    - images フィールドを content 配列（image_url）に変換
    - tool_calls に id / type が欠けている場合は補完
    """
    # Pass 1: tool_call_id から ID マッピングを構築
    # vibe-coder が履歴で送る assistant.tool_calls には id が含まれないが、
    # tool.tool_call_id には ID が含まれるので、それを使って補完する
    tool_call_ids = []
    for i, m in enumerate(messages):
        if m.get("role") == "tool" and m.get("tool_call_id"):
            tool_call_ids.append((i, m["tool_call_id"]))
    
    out = []
    tool_id_idx = 0
    
    for i, m in enumerate(messages):
        msg = dict(m)
        
        # tool role メッセージはそのまま通す（tool_call_id を保持）
        if msg.get("role") == "tool":
            # OpenAI requires tool_call_id field
            # Ollama native では tool role メッセージがそのまま送られる
            tool_call_id = msg.get("tool_call_id", "")
            logger.debug(f"Tool message: tool_call_id={tool_call_id}, content={msg.get('content', '')[:50]}...")
            out.append(msg)
            continue
        
        # tool_calls.function.arguments が Ollama native では dict → OpenAI では str
        if "tool_calls" in msg and msg["tool_calls"]:
            tcs = []
            for tc_idx, tc in enumerate(msg["tool_calls"]):
                tc2 = dict(tc)
                fn = dict(tc2.get("function", {}))
                args = fn.get("arguments", {})
                if isinstance(args, dict):
                    fn["arguments"] = json.dumps(args)
                tc2["function"] = fn
                
                # OpenAI requires id and type fields
                if "id" not in tc2:
                    # vibe-coder の履歴には ID がないので、次の tool メッセージから補完
                    if tool_id_idx < len(tool_call_ids):
                        tool_msg_idx, tool_call_id = tool_call_ids[tool_id_idx]
                        if tool_msg_idx > i:  # この assistant メッセージの後に tool メッセージがある
                            tc2["id"] = tool_call_id
                            logger.debug(f"Recovered tool_call ID from next tool message: {tool_call_id} for function: {fn.get('name')}")
                            tool_id_idx += 1
                        else:
                            # フォールバック: 新しい ID を生成
                            tc2["id"] = f"call_{uuid.uuid4().hex[:8]}"
                            logger.debug(f"Generated tool_call ID: {tc2['id']} for function: {fn.get('name')}")
                    else:
                        # フォールバック: 新しい ID を生成
                        tc2["id"] = f"call_{uuid.uuid4().hex[:8]}"
                        logger.debug(f"Generated tool_call ID: {tc2['id']} for function: {fn.get('name')}")
                else:
                    logger.debug(f"Using existing tool_call ID: {tc2['id']} for function: {fn.get('name')}")
                
                if "type" not in tc2:
                    tc2["type"] = "function"
                tcs.append(tc2)
            msg["tool_calls"] = tcs
        # images フィールド (Ollama native multipart) → OpenAI content array
        if "images" in msg and msg.get("images"):
            text_content = msg.get("content", "")
            content_parts = []
            if text_content:
                content_parts.append({"type": "text", "text": text_content})
            for img_b64 in msg["images"]:
                content_parts.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,{img_b64}"},
                })
            msg["content"] = content_parts
            del msg["images"]
        out.append(msg)
    return out


def _ollama_payload_to_openai(ollama_body: dict) -> dict:
    """Ollama native /api/chat ペイロード → OpenAI /v1/chat/completions ペイロード変換。"""
    options = ollama_body.get("options", {})
    messages = _ollama_messages_to_openai(ollama_body.get("messages", []))

    openai_body: dict = {
        "model":    ollama_body["model"],
        "messages": messages,
        "stream":   ollama_body.get("stream", True),
    }

    # options → OpenAI top-level parameters
    if "num_predict" in options:
        openai_body["max_tokens"] = options["num_predict"]
    if "temperature" in options:
        openai_body["temperature"] = options["temperature"]

    # tools
    if ollama_body.get("tools"):
        openai_body["tools"] = ollama_body["tools"]

    # stream_options: usage を取得するために include_usage を要求する
    # （非対応バックエンドはこのフィールドを無視する）
    if openai_body.get("stream"):
        openai_body["stream_options"] = {"include_usage": True}

    return openai_body


def _openai_response_to_ollama(openai_resp: dict) -> dict:
    """非ストリーミング: OpenAI レスポンス → Ollama native レスポンス変換。"""
    choice = openai_resp.get("choices", [{}])[0]
    message = dict(choice.get("message", {}))

    # tool_calls.function.arguments: str → dict
    if "tool_calls" in message and message["tool_calls"]:
        tcs = []
        for tc in message["tool_calls"]:
            tc2 = dict(tc)
            fn = dict(tc2.get("function", {}))
            args = fn.get("arguments", "")
            if isinstance(args, str):
                try:
                    fn["arguments"] = json.loads(args)
                except json.JSONDecodeError:
                    fn["arguments"] = {}
            tc2["function"] = fn
            # id と type を保持（vibe-coder の履歴管理に必要）
            # Ollama native では通常不要だが、tool_call_id との整合性のため保持
            if tc2.get("id"):
                logger.debug(f"Returning tool_call (non-stream) to vibe-coder: id={tc2['id']}, name={fn.get('name')}")
            tcs.append(tc2)
        message["tool_calls"] = tcs

    usage = openai_resp.get("usage", {})
    raw_finish = (openai_resp.get("choices") or [{}])[0].get("finish_reason") or "stop"
    finish_reason = raw_finish if raw_finish in ("stop", "tool_calls", "length") else "stop"
    return {
        "message":           message,
        "done":              True,
        "done_reason":       finish_reason,
        "prompt_eval_count": usage.get("prompt_tokens", 0),
        "eval_count":        usage.get("completion_tokens", 0),
    }


# ─────────────────────────────────────────────
# ストリーミング tool_calls 断片マージャー
# ─────────────────────────────────────────────

class _ToolCallMerger:
    """
    OpenAI streaming では tool_calls.function.arguments が複数チャンクに分割される。
    最終チャンク (finish_reason != None) が来るまで蓄積し、完成したら Ollama に送る。
    """

    def __init__(self):
        self._tc_acc: dict[int, dict] = {}  # index → {id, name, arguments_str, type}
        self._content_acc: list[str] = []

    def feed(self, chunk_data: dict) -> list[bytes]:
        """チャンクを受け取り、出力できる NDJSON 行のリストを返す。"""
        choices = chunk_data.get("choices", [])
        if not choices:
            return []

        choice = choices[0]
        delta = choice.get("delta", {})
        finish = choice.get("finish_reason")

        # content accumulation
        c = delta.get("content")
        if c:
            self._content_acc.append(c)
            # content は逐次出力する
            msg = {"role": "assistant", "content": c}
            line = json.dumps({"message": msg, "done": False}) + "\n"
            return [line.encode()]

        # tool_calls accumulation
        for tc in delta.get("tool_calls", []):
            idx = tc.get("index", 0)
            fn = tc.get("function", {})
            if idx not in self._tc_acc:
                self._tc_acc[idx] = {
                    "id": tc.get("id", ""),
                    "type": tc.get("type", "function"),
                    "name": fn.get("name", ""),
                    "arguments": ""
                }
            # Update fields
            if tc.get("id"):
                self._tc_acc[idx]["id"] = tc["id"]
            if tc.get("type"):
                self._tc_acc[idx]["type"] = tc["type"]
            if fn.get("name"):
                self._tc_acc[idx]["name"] = fn["name"]
            self._tc_acc[idx]["arguments"] += fn.get("arguments", "")

        if finish is not None:
            # finish_reason → Ollama done_reason に正規化
            done_reason = finish if finish in ("stop", "tool_calls", "length") else "stop"
            # 蓄積済み tool_calls を emit
            out = []
            if self._tc_acc:
                tcs = []
                for idx in sorted(self._tc_acc.keys()):
                    acc = self._tc_acc[idx]
                    try:
                        args_dict = json.loads(acc["arguments"]) if acc["arguments"] else {}
                    except json.JSONDecodeError:
                        args_dict = {"_raw": acc["arguments"]}
                    tc_obj = {"function": {"name": acc["name"], "arguments": args_dict}}
                    # id と type を保持（vibe-coder の履歴管理に必要）
                    if acc["id"]:
                        tc_obj["id"] = acc["id"]
                        logger.debug(f"Returning tool_call to vibe-coder: id={acc['id']}, name={acc['name']}")
                    if acc["type"]:
                        tc_obj["type"] = acc["type"]
                    tcs.append(tc_obj)
                msg = {"role": "assistant", "content": "", "tool_calls": tcs}
                line = json.dumps({"message": msg, "done": False}) + "\n"
                out.append(line.encode())
            # done sentinel
            usage = chunk_data.get("usage") or {}
            done_line = json.dumps({
                "message":           {"role": "assistant", "content": ""},
                "done":              True,
                "done_reason":       done_reason,
                "prompt_eval_count": usage.get("prompt_tokens", 0),
                "eval_count":        usage.get("completion_tokens", 0),
            }) + "\n"
            out.append(done_line.encode())
            return out

        return []


# ─────────────────────────────────────────────
# HTTP リクエストハンドラー
# ─────────────────────────────────────────────

class OllamaProxyHandler(BaseHTTPRequestHandler):
    """Ollama native API をエミュレートし OpenAI API へプロキシする。"""

    # アクセスログを標準エラーに出力 (LOG_LEVEL=WARNING 以上では抑制)
    def log_message(self, fmt, *args):
        if logger.level <= logging.INFO:
            print(f"[fake-ollama] {self.address_string()} - {fmt % args}", file=sys.stderr)

    def _send_json(self, status: int, body: dict):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {}

    # ── Ollama パススルーモード共通メソッド ──────────────────────────────
    def _handle_passthrough_post(self, path: str) -> None:
        """
        Ollama バックエンドへ POST リクエストをそのまま転送する（API 変換なし）。
        stream フィールドを peek してストリーミング/非ストリーミングを判別する。
        """
        length = int(self.headers.get("Content-Length", 0))
        raw_body = self.rfile.read(length) if length > 0 else b"{}"
        # stream フィールドだけ peek（Ollama デフォルト: stream=True）
        streaming = True
        try:
            streaming = json.loads(raw_body).get("stream", True)
        except (json.JSONDecodeError, ValueError):
            pass

        logger.debug(f"[passthrough] POST {path} stream={streaming}")
        if streaming:
            try:
                conn, resp = _backend_stream_raw(path, raw_body)
            except OSError as e:
                self._send_json(500, {"error": str(e)})
                return
            self._handle_passthrough_stream(conn, resp)
        else:
            # 非ストリーミング LLM 推論は応答まで時間がかかるため inference=True で延長タイムアウトを使う
            status, resp_body = _backend_request_raw("POST", path, raw_body, inference=True)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)

    def _handle_passthrough_stream(self, conn, resp) -> None:
        """Ollama NDJSON レスポンスをバイトのままクライアントへパイプする。"""
        logger.debug(f"[passthrough] streaming response status={resp.status}")
        if resp.status != 200:
            body = resp.read()
            conn.close()
            # Ollama ネイティブのエラーは {"error": "..."など}の形式が多いのでそのまま迭信する
            try:
                err_body = json.loads(body)
            except (json.JSONDecodeError, ValueError):
                err_body = {"error": body.decode(errors="replace")}
            self._send_json(resp.status, err_body)
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        try:
            while True:
                chunk = resp.read(4096)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except OSError as e:
            if e.errno not in _CLIENT_DISCONNECT_ERRNOS:
                raise
        finally:
            conn.close()

    def _handle_passthrough_get(self, path: str) -> None:
        """Ollama バックエンドへ GET リクエストをそのまま転送する。"""
        logger.debug(f"[passthrough] GET {path}")
        status, resp_body = _backend_request_raw("GET", path)
        logger.debug(f"[passthrough] GET {path} → status={status}")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp_body)))
        self.end_headers()
        self.wfile.write(resp_body)

    # ── GET /api/version ──────────────────────────────────────────────
    def _handle_version(self):
        self._send_json(200, {"version": FAKE_VERSION})

    # ── GET /api/tags ─────────────────────────────────────────────────
    def _handle_tags(self):
        if _is_ollama_backend:
            self._handle_passthrough_get("/api/tags")
            return
        status, body = _backend_request("GET", "/models")
        if status != 200:
            self._send_json(status, {"error": _extract_backend_error(status, body)})
            return
        data = json.loads(body)
        models = [
            {
                "name":        m["id"],
                "modified_at": "2024-01-01T00:00:00Z",
                "size":        0,
                "details":     {},
            }
            for m in data.get("data", [])
        ]
        self._send_json(200, {"models": models})

    # ── POST /api/chat ────────────────────────────────────────────────
    def _handle_chat(self):
        if _is_ollama_backend:
            self._handle_passthrough_post("/api/chat")
            return
        ollama_body = self._read_body()
        openai_body = _ollama_payload_to_openai(ollama_body)
        streaming   = openai_body.get("stream", True)
        
        # Debug: log request messages
        if logger.level <= logging.DEBUG:
            logger.debug(f"Chat request: model={openai_body['model']}, stream={streaming}")
            for i, msg in enumerate(openai_body.get("messages", [])):
                role = msg.get("role")
                if role == "tool":
                    logger.debug(f"  msg[{i}]: role=tool, tool_call_id={msg.get('tool_call_id')}")
                elif "tool_calls" in msg:
                    logger.debug(f"  msg[{i}]: role={role}, tool_calls={len(msg['tool_calls'])} items")
                else:
                    content_preview = str(msg.get("content", ""))[:50]
                    logger.debug(f"  msg[{i}]: role={role}, content={content_preview}...")

        try:
            conn, resp = _backend_stream("POST", "/chat/completions", openai_body)
        except OSError as e:
            self._send_json(500, {"error": str(e)})
            return

        if streaming:
            self._handle_chat_stream(conn, resp)
        else:
            self._handle_chat_nostream(conn, resp)

    def _handle_chat_stream(self, conn, resp):
        """OpenAI SSE を受け取り Ollama NDJSON にして送出する。"""
        if resp.status != 200:
            body = resp.read()
            conn.close()
            self._send_json(resp.status, {"error": _extract_backend_error(resp.status, body)})
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        merger = _ToolCallMerger()
        client_disconnected = False
        # OpenAI SSE では usage が finish_reason チャンクとは別の後続チャンクで
        # 届くことがある（stream_options.include_usage=true 時）。
        # 全チャンクから usage を収集し、[DONE] 到着時に done sentinel へ反映する。
        accumulated_usage = {}           # 全 SSE チャンクから収集した usage
        pending_done_data = None         # done sentinel（[DONE] まで送信を保留）

        try:
            # SSE はサーバー実装・ネットワーク条件によって 1行が複数パケットに
            # 分割されることがある。HTTPResponse のイテレータ (readline) は
            # チャンク境界を透過的に処理するが、パケット分割には対応できない
            # 場合があるため、read(n) でバイト列を読み込み、バイトバッファに
            # 蓄積して自前で b"\n" 分割する。decode はフレーム（行）単位で
            # 行うため、マルチバイト文字がチャンク境界を跨いでも文字化けしない。
            bbuf = b""
            done_received = False
            while not done_received:
                raw = resp.read(4096)
                if not raw:
                    break
                bbuf += raw

                # バッファ内の完全な行をすべて処理する
                while b"\n" in bbuf:
                    line_bytes, bbuf = bbuf.split(b"\n", 1)
                    line = line_bytes.rstrip(b"\r").decode("utf-8", errors="replace").strip()
                    if not line:
                        continue

                    if not line.startswith("data:"):
                        # event:, id:, :comment など SSE メタフィールドは無視する。
                        # Ollama/OpenAI は data: のみ使用するが、将来 event: が追加されても
                        # ここで明示的にスキップするため壊れない。
                        continue
                    payload = line[5:].strip()

                    if payload == "[DONE]":
                        # pending_done_data を accumulated_usage で上書きして送信。
                        # pending_done_data がない場合は最低限のフォールバックを生成する。
                        final_done = pending_done_data or {
                            "message":           {"role": "assistant", "content": ""},
                            "done":              True,
                            "done_reason":       "stop",
                            "prompt_eval_count": 0,
                            "eval_count":        0,
                        }
                        if accumulated_usage:
                            final_done["prompt_eval_count"] = accumulated_usage.get(
                                "prompt_tokens", final_done.get("prompt_eval_count", 0))
                            final_done["eval_count"] = accumulated_usage.get(
                                "completion_tokens", final_done.get("eval_count", 0))
                        self.wfile.write((json.dumps(final_done) + "\n").encode())
                        self.wfile.flush()
                        done_received = True
                        break

                    try:
                        chunk_data = json.loads(payload)
                    except json.JSONDecodeError:
                        continue

                    # usage チャンク（finish_reason チャンクとは別に届くことがある）
                    if chunk_data.get("usage"):
                        accumulated_usage = chunk_data["usage"]

                    for ndjson_bytes in merger.feed(chunk_data):
                        obj = json.loads(ndjson_bytes)
                        if obj.get("done"):
                            # done sentinel は [DONE] まで送信を保留する
                            # → [DONE] 直前の usage チャンクで usage を上書きできる
                            pending_done_data = obj
                        else:
                            self.wfile.write(ndjson_bytes)
                            self.wfile.flush()

        except OSError as _e:
            # クライアントが途中切断した。バックエンドへのドレインはせず即座にクローズ。
            # ドレインを試みるとバックエンドが送出し続けている間スレッドがブロックする。
            # Solaris では ECONNABORTED / ENOTCONN が素の OSError で届くため
            # errno で判定する (BrokenPipeError / ConnectionResetError は
            # その OSError サブクラスなので _CLIENT_DISCONNECT_ERRNOS に含まれる)。
            if _e.errno not in _CLIENT_DISCONNECT_ERRNOS:
                raise
            client_disconnected = True
        finally:
            if client_disconnected:
                # 途中切断: バックエンド接続は再利用せず即座に閉じる
                conn.close()
            else:
                # 正常完了: resp.read() ドレインは chunked terminator 待ちで
                # 最大 _STREAM_TIMEOUT (120s) ブロックする可能性があるため行わない。
                # LLM レイテンシに比べ新規 TCP 接続コスト (<1ms) は無視できる。
                conn.close()

    def _handle_chat_nostream(self, conn, resp):
        status = resp.status
        try:
            body = resp.read()
        except Exception as e:
            conn.close()
            self._send_json(500, {"error": str(e)})
            return

        if not resp.will_close:
            _conn_pool.release(conn)
        else:
            conn.close()

        if status != 200:
            self._send_json(status, {"error": _extract_backend_error(status, body)})
            return

        openai_resp = json.loads(body)
        self._send_json(status, _openai_response_to_ollama(openai_resp))

    # ── POST /api/tokenize ────────────────────────────────────────────
    def _handle_tokenize(self):
        if _is_ollama_backend:
            self._handle_passthrough_post("/api/tokenize")
            return
        global _tokenize_backend_unsupported
        body = self._read_body()
        model = body.get("model", "")
        text = body.get("text", "")

        if not _tokenize_backend_unsupported:
            # バックエンドに委譲を試みる。対応していれば正確なトークン数が得られる。
            status, resp_bytes = _backend_request(
                "POST", "/tokenize", {"model": model, "text": text}
            )
            if status == 200:
                try:
                    data = json.loads(resp_bytes)
                    if "tokens" in data:
                        self._send_json(200, data)
                        return
                except (json.JSONDecodeError, KeyError):
                    pass
            # 404 または不正なレスポンス → バックエンドは非対応と確定
            _tokenize_backend_unsupported = True
            logger.warning(
                "Backend does not support /tokenize (status=%d). "
                "Falling back to len(text)//4 approximation — "
                "context window estimates will be inaccurate for non-ASCII/code text.",
                status,
            )

        # フォールバック: 文字数 ÷ 4 の近似値
        n = max(1, len(text) // 4)
        self._send_json(200, {"tokens": list(range(n))})

    # ── POST /api/pull ────────────────────────────────────────────────
    def _handle_pull(self):
        """Ollama モード時はリアルの Ollama /api/pull へパススルーする。
        OpenAI モード時は no-op stub: バックエンドにモデルが既にある前提で即座に success を返す。"""
        if _is_ollama_backend:
            self._handle_passthrough_post("/api/pull")
            return
        body_req = self._read_body()
        model = body_req.get("name", "(unknown)")
        logger.debug(f"pull {model!r} → no-op stub (backend assumed to have the model)")
        lines = [
            {"status": "pulling manifest"},
            {"status": "success"},
        ]
        body = b"".join((json.dumps(l) + "\n").encode() for l in lines)
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    # ── POST /api/embed ───────────────────────────────────────────────
    def _handle_embed(self):
        if _is_ollama_backend:
            self._handle_passthrough_post("/api/embed")
            return
        body = self._read_body()
        openai_body = {"model": body["model"], "input": body.get("input", "")}
        status, resp_bytes = _backend_request("POST", "/embeddings", openai_body)
        if status != 200:
            self._send_json(status, {"error": _extract_backend_error(status, resp_bytes)})
            return
        data = json.loads(resp_bytes)
        embeddings = [item["embedding"] for item in data.get("data", [])]
        self._send_json(200, {"embeddings": embeddings})

    # ── POST /api/embeddings ──────────────────────────────────────────
    def _handle_embeddings(self):
        if _is_ollama_backend:
            self._handle_passthrough_post("/api/embeddings")
            return
        body = self._read_body()
        # prompt (旧 Ollama) → input (OpenAI)
        input_text = body.get("prompt") or body.get("input", "")
        openai_body = {"model": body["model"], "input": input_text}
        status, resp_bytes = _backend_request("POST", "/embeddings", openai_body)
        if status != 200:
            self._send_json(status, {"error": _extract_backend_error(status, resp_bytes)})
            return
        data = json.loads(resp_bytes)
        items = data.get("data", [])
        embedding = items[0]["embedding"] if items else []
        self._send_json(200, {"embedding": embedding})

    # ── POST /api/generate ──────────────────────────────────────────
    def _handle_generate(self):
        if _is_ollama_backend:
            self._handle_passthrough_post("/api/generate")
            return
        self._send_json(501, {"error": "not implemented in OpenAI backend mode"})

    # ── POST /api/show ────────────────────────────────────────────────
    def _handle_show(self):
        if _is_ollama_backend:
            self._handle_passthrough_post("/api/show")
            return
        self._send_json(501, {"error": "not implemented in OpenAI backend mode"})

    # ── GET /api/ps ───────────────────────────────────────────────────
    def _handle_ps(self):
        if _is_ollama_backend:
            self._handle_passthrough_get("/api/ps")
            return
        self._send_json(501, {"error": "not implemented in OpenAI backend mode"})

    # ── POST /api/push ────────────────────────────────────────────────
    def _handle_push(self):
        if _is_ollama_backend:
            self._handle_passthrough_post("/api/push")
            return
        self._send_json(501, {"error": "not implemented in OpenAI backend mode"})

    # ── POST /api/create ──────────────────────────────────────────────
    def _handle_create(self):
        if _is_ollama_backend:
            self._handle_passthrough_post("/api/create")
            return
        self._send_json(501, {"error": "not implemented in OpenAI backend mode"})

    # ── POST /api/copy ────────────────────────────────────────────────
    def _handle_copy(self):
        if _is_ollama_backend:
            self._handle_passthrough_post("/api/copy")
            return
        self._send_json(501, {"error": "not implemented in OpenAI backend mode"})

    # ── DELETE パススルー共通メソッド ─────────────────────────────────
    def _handle_passthrough_delete(self, path: str) -> None:
        """Ollama バックエンドへ DELETE リクエストをそのまま転送する。"""
        logger.debug(f"[passthrough] DELETE {path}")
        length = int(self.headers.get("Content-Length", 0))
        raw_body = self.rfile.read(length) if length > 0 else None
        status, resp_body = _backend_request_raw("DELETE", path, raw_body)
        logger.debug(f"[passthrough] DELETE {path} → status={status}")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp_body)))
        self.end_headers()
        self.wfile.write(resp_body)

    # ── ルーティング ──────────────────────────────────────────────────
    def do_GET(self):
        path = self.path.split("?")[0]
        logger.info(f"GET {path}")
        if path == "/api/version":
            self._handle_version()
        elif path == "/api/tags":
            self._handle_tags()
        elif path == "/api/ps":
            self._handle_ps()
        else:
            logger.warning(f"Unknown GET endpoint: {path}")
            self._send_json(404, {"error": f"unknown endpoint: {path}"})

    def do_POST(self):
        path = self.path.split("?")[0]
        logger.info(f"POST {path}")
        if path == "/api/chat":
            self._handle_chat()
        elif path == "/api/generate":
            self._handle_generate()
        elif path == "/api/tokenize":
            self._handle_tokenize()
        elif path == "/api/pull":
            self._handle_pull()
        elif path == "/api/push":
            self._handle_push()
        elif path == "/api/create":
            self._handle_create()
        elif path == "/api/copy":
            self._handle_copy()
        elif path == "/api/show":
            self._handle_show()
        elif path == "/api/embed":
            self._handle_embed()
        elif path == "/api/embeddings":
            self._handle_embeddings()
        else:
            logger.warning(f"Unknown POST endpoint: {path}")
            self._send_json(404, {"error": f"unknown endpoint: {path}"})

    # ── DELETE /api/delete ────────────────────────────────────────────
    def _handle_delete(self):
        """Ollama モード時はリアルの Ollama /api/delete へパススルーする。
        OpenAI モード時は no-op stub: 即座に 200 を返す。"""
        if _is_ollama_backend:
            self._handle_passthrough_delete("/api/delete")
            return
        body_req = self._read_body()
        model = body_req.get("name", "(unknown)")
        logger.debug(f"delete {model!r} → no-op stub")
        self._send_json(200, {"status": "ok"})

    def do_DELETE(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/delete":
            self._handle_delete()
        else:
            self._send_json(404, {"error": f"unknown path: {path}"})
            logger.warning(f"Unknown DELETE endpoint: {path}")


# ─────────────────────────────────────────────
# CLI サブコマンド
# ─────────────────────────────────────────────

def cmd_version():
    print(f"ollama version {FAKE_VERSION}")


def cmd_serve(log_level: str | None = None):
    """Ollama API サーバーを起動"""
    # ログレベルを更新（グローバル再代入を避け、既存ロガーを直接変更してスレッド安全にする）
    if log_level:
        logging.getLogger("fake_ollama").setLevel(
            getattr(logging, log_level.upper(), logging.INFO)
        )
    
    if not OPENAI_API_KEY:
        print("⚠️  警告: OPENAI_API_KEY が設定されていません。", file=sys.stderr)
        print("        export OPENAI_API_KEY=your-api-key", file=sys.stderr)
        print("        export OPENAI_BASE_URL=http://your-backend-host:4000 (optional)", file=sys.stderr)

    masked_key = ("*" * (len(OPENAI_API_KEY) - 4) + OPENAI_API_KEY[-4:]) if len(OPENAI_API_KEY) >= 4 else "****"
    print(f"[fake-ollama] Serving Ollama-compatible API at http://{OLLAMA_HOST}:{OLLAMA_PORT}",
          file=sys.stderr)
    print(f"[fake-ollama] Backend: {BACKEND_BASE} (key: ...{masked_key})", file=sys.stderr)
    logger.info(f"Starting server on {OLLAMA_HOST}:{OLLAMA_PORT}")
    logger.info(f"Log level: {logger.level} ({logging.getLevelName(logger.level)})")

    # バックエンドタイプを自動検出する。
    # serve_forever() より前のシングルスレッド起動シーケンスなのでグローバル書き換えは安全。
    global _is_ollama_backend, _BACKEND_HTTP_PREFIX
    backend_type = _detect_backend_type()
    if backend_type == "ollama":
        _is_ollama_backend = True
        _BACKEND_HTTP_PREFIX = ""  # /v1 プレフィックス不要——Ollama API は /api/* パスを直接使用
        print("[fake-ollama] Mode: Ollama pass-through (no API translation)", file=sys.stderr)
        logger.info("Ollama pass-through mode: requests forwarded without API translation")
    else:
        print("[fake-ollama] Mode: OpenAI-compatible translation", file=sys.stderr)
        logger.info("OpenAI-compatible translation mode")

    class _ThreadedServer(ThreadingMixIn, HTTPServer):
        """同時接続数を _MAX_THREADS に制限する HTTP サーバー。

        _thread_semaphore を non-blocking で取得し、失敗時はソケットに直接
        HTTP 503 を書き込んで閉じる。セマフォはスレッド内で必ず解放する。
        """
        daemon_threads = True

        def process_request(self, request, client_address):
            if not _thread_semaphore.acquire(blocking=False):
                logger.warning(
                    f"同時接続上限 ({_MAX_THREADS}) 超過: {client_address[0]}からの接続を拒否"
                )
                _resp = (
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: 40\r\n"
                    b"\r\n"
                    b'{"error":"too many concurrent requests"}'
                )
                try:
                    request.sendall(_resp)
                except Exception:
                    pass
                self.close_request(request)
                return
            # セマフォ取得済み。process_request_thread 内で必ず解放する。
            super().process_request(request, client_address)

        def process_request_thread(self, request, client_address):
            try:
                super().process_request_thread(request, client_address)
            finally:
                _thread_semaphore.release()

    server = _ThreadedServer((OLLAMA_HOST, OLLAMA_PORT), OllamaProxyHandler)
    try:
        logger.info("Server started")
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[fake-ollama] Stopped.", file=sys.stderr)
        logger.info("Server stopped")


def cmd_pull(model: str):
    """コンソールに fake progress を表示してから HTTP /api/pull を呼ぶ。"""
    frames = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
    stages = [
        "pulling manifest",
        "verifying sha256 digest",
        "writing manifest",
        "removing any unused layers",
        "success",
    ]
    for stage in stages:
        for _ in range(5):
            for f in frames:
                print(f"\r  {f}  {stage}    ", end="", flush=True)
                time.sleep(0.06)
    print(f"\rpulled {model} ✅" + " " * 30)


def cmd_list():
    """実行中の fake-ollama サーバーからモデル一覧を取得して表示する。"""
    try:
        conn = http.client.HTTPConnection("127.0.0.1", OLLAMA_PORT, timeout=5)
        conn.request("GET", "/api/tags")
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
    except OSError:
        print(
            "Error: could not connect to fake-ollama server,"
            " run 'fake-ollama serve' to start it",
            file=sys.stderr,
        )
        sys.exit(1)

    if resp.status != 200:
        try:
            msg = json.loads(body).get("error", body.decode(errors="replace"))
        except Exception:
            msg = body.decode(errors="replace")
        print(f"Error: server returned {resp.status}: {msg}", file=sys.stderr)
        sys.exit(1)

    data = json.loads(body)
    models = [m["name"] for m in data.get("models", [])]
    if not models:
        print("(no models)")
        return
    print("NAME")
    for m in models:
        print(f"  {m}")


def not_implemented(subcmd: str):
    print(f"ollama: '{subcmd}' is not implemented in fake-ollama", file=sys.stderr)
    sys.exit(1)


# ─────────────────────────────────────────────
# エントリポイント
# ─────────────────────────────────────────────

def _probe_ollama_version_for_help(timeout: int = 2) -> str | None:
    """-h 表示用に Ollama バックエンドのバージョンを素早くプローブする。
    成功したらバージョン文字列を返す。バックエンドが未起動または Ollama でなければ None。
    _detect_backend_type() より短いタイムアウトを使用し、ブロックしないようにする。"""
    try:
        if _BACKEND_SCHEME == "https":
            conn = http.client.HTTPSConnection(_BACKEND_HOST, _BACKEND_PORT, timeout=timeout)
        else:
            conn = http.client.HTTPConnection(_BACKEND_HOST, _BACKEND_PORT, timeout=timeout)
        conn.request("GET", "/api/version")
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        if resp.status == 200:
            data = json.loads(body)
            if "version" in data:
                return str(data["version"])
    except Exception:
        pass
    return None


def main():
    args = sys.argv[1:]

    if not args or args[0] in ("-h", "--help"):
        ollama_version = _probe_ollama_version_for_help()
        if ollama_version is not None:
            # パススルーモード検出――本物 Ollama に近いヘルプを表示
            print(f"fake-ollama [passthrough \u2192 Ollama {ollama_version}]")
            print("Large language model runner")
            print()
            print("Usage:")
            print("  ollama [flags]")
            print("  ollama [command]")
            print()
            print("Available Commands:")
            print("  serve       Start Ollama")
            print("  create      Create a model                    (Not implemented)")
            print("  show        Show information for a model      (Not implemented)")
            print("  run         Run a model                       (Not implemented)")
            print("  stop        Stop a running model              (Not implemented)")
            print("  pull        Pull a model from a registry")
            print("  push        Push a model to a registry        (Not implemented)")
            print("  list        List models")
            print("  ps          List running models               (Not implemented)")
            print("  cp          Copy a model                      (Not implemented)")
            print("  rm          Remove a model                    (Not implemented)")
            print("  help        Help about any command            (Not implemented)")
            print()
            print("Flags:")
            print("  -h, --help      help for ollama")
            print("  -v, --version   Show version information")
        else:
            # OpenAI 互換モードまたはバックエンド未起動
            print("Usage: ollama <command>")
            print("Commands:")
            print("  serve [--debug|--verbose|--quiet]  Start Ollama-compatible API server")
            print("  pull <model>                       Pull a model (no-op)")
            print("  list, ls                           List available models")
            print("  version, --version, -v             Show version")
        sys.exit(0)

    cmd = args[0]

    if cmd in ("--version", "version", "-v"):
        cmd_version()
    elif cmd == "serve":
        # serve のオプション処理
        log_level = None
        if len(args) > 1:
            opt = args[1]
            if opt == "--debug":
                log_level = "DEBUG"
            elif opt == "--verbose" or opt == "-v":
                log_level = "INFO"
            elif opt == "--quiet" or opt == "-q":
                log_level = "WARNING"
        cmd_serve(log_level)
    elif cmd == "pull":
        if len(args) < 2:
            print("Usage: ollama pull <model>", file=sys.stderr)
            sys.exit(1)
        cmd_pull(args[1])
    elif cmd == "list" or cmd == "ls":
        cmd_list()
    elif cmd == "run":
        print("fake-ollama: 'run' (interactive) is not supported. Use vibe-local instead.",
              file=sys.stderr)
        sys.exit(1)
    else:
        not_implemented(cmd)


if __name__ == "__main__":
    main()
