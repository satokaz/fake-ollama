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
"""

import http.server
import json
import logging
import os
import sys
import time
import threading
import traceback
import urllib.request
import urllib.error
from http.server import HTTPServer, BaseHTTPRequestHandler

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

BACKEND_BASE = f"{OPENAI_BASE_URL}/v1"

# ─────────────────────────────────────────────
# ヘルパー関数
# ─────────────────────────────────────────────

def _backend_request(method: str, path: str, body: dict | None = None) -> tuple[int, bytes]:
    """バックエンドへ HTTP リクエストを送り (status, body_bytes) を返す。"""
    url = f"{BACKEND_BASE}{path}"
    data = json.dumps(body).encode() if body is not None else None
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {OPENAI_API_KEY}",
    }
    
    logger.debug(f"Backend request: {method} {url}")
    
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            status = resp.status
            body_bytes = resp.read()
            logger.debug(f"Backend response: {status} ({len(body_bytes)} bytes)")
            return status, body_bytes
    except urllib.error.HTTPError as e:
        status = e.code
        body_bytes = e.read()
        logger.warning(f"Backend error: {method} {path} -> {status}")
        return status, body_bytes
    except Exception as e:
        logger.error(f"Backend connection failed: {e}", exc_info=logger.level <= logging.DEBUG)
        raise
    except Exception as e:
        err = json.dumps({"error": str(e)}).encode()
        return 500, err


def _backend_stream(method: str, path: str, body: dict) -> urllib.request.Request:
    """ストリーミング用: urllib オブジェクトを返す (Context Manager)。"""
    url = f"{BACKEND_BASE}{path}"
    data = json.dumps(body).encode()
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {OPENAI_API_KEY}",
    }
    return urllib.request.Request(url, data=data, headers=headers, method=method)


def _openai_messages_to_ollama(messages: list) -> list:
    """
    OpenAI 形式→ Ollama native への変換 (引き数の方向反転)。
    実際にはvibe-coder が Ollama native で送ってくるので、
    ここでは Ollama native → OpenAI の変換を行う。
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
                            import uuid
                            tc2["id"] = f"call_{uuid.uuid4().hex[:8]}"
                            logger.debug(f"Generated tool_call ID: {tc2['id']} for function: {fn.get('name')}")
                    else:
                        # フォールバック: 新しい ID を生成
                        import uuid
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
    messages = _openai_messages_to_ollama(ollama_body.get("messages", []))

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

    return openai_body


def _openai_chunk_to_ollama_ndjson(chunk_data: dict, usage_acc: dict) -> bytes | None:
    """
    OpenAI SSE の1チャンク → Ollama NDJSON の1行。
    usage_acc は累計トークン数 (done 行出力のため) を蓄積する dict。
    None を返した場合は skip。
    """
    choices = chunk_data.get("choices", [])
    if not choices:
        # usage only chunk など
        u = chunk_data.get("usage")
        if u:
            usage_acc["prompt"] = u.get("prompt_tokens", 0)
            usage_acc["completion"] = u.get("completion_tokens", 0)
        return None

    choice = choices[0]
    delta = choice.get("delta", {})
    finish = choice.get("finish_reason")

    msg: dict = {"role": delta.get("role", "assistant")}

    content = delta.get("content")
    if content:
        msg["content"] = content
    else:
        msg["content"] = ""

    # tool_calls
    if delta.get("tool_calls"):
        tcs = []
        for tc in delta["tool_calls"]:
            fn = dict(tc.get("function", {}))
            args = fn.get("arguments", "")
            # arguments が文字列の場合 JSON parse → dict
            if isinstance(args, str) and args:
                try:
                    fn["arguments"] = json.loads(args)
                except json.JSONDecodeError:
                    # ストリーミング中の断片は蓄積が必要 — 後述の _StreamingMerger で処理
                    fn["arguments"] = args
            tc2 = {"function": fn}
            # id と type を保持（vibe-coder が履歴保存時に必要）
            if "id" in tc:
                tc2["id"] = tc["id"]
            if "type" in tc:
                tc2["type"] = tc["type"]
            tcs.append(tc2)
        msg["tool_calls"] = tcs
        msg.pop("content", None)

    done = finish is not None

    if done:
        usage_acc["prompt"]     = chunk_data.get("usage", {}).get("prompt_tokens", 0)
        usage_acc["completion"] = chunk_data.get("usage", {}).get("completion_tokens", 0)

    ollama_chunk = {
        "message": msg,
        "done":    done,
    }
    if done:
        ollama_chunk["prompt_eval_count"] = usage_acc.get("prompt", 0)
        ollama_chunk["eval_count"]        = usage_acc.get("completion", 0)

    return (json.dumps(ollama_chunk) + "\n").encode()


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
    return {
        "message":           message,
        "done":              True,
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
            usage_acc = {}
            usage = chunk_data.get("usage") or {}
            usage_acc["prompt"]     = usage.get("prompt_tokens", 0)
            usage_acc["completion"] = usage.get("completion_tokens", 0)
            done_line = json.dumps({
                "message":           {"role": "assistant", "content": ""},
                "done":              True,
                "prompt_eval_count": usage_acc["prompt"],
                "eval_count":        usage_acc["completion"],
            }) + "\n"
            out.append(done_line.encode())
            return out

        return []


# ─────────────────────────────────────────────
# HTTP リクエストハンドラー
# ─────────────────────────────────────────────

class OllamaProxyHandler(BaseHTTPRequestHandler):
    """Ollama native API をエミュレートし OpenAI API へプロキシする。"""

    # アクセスログを標準エラーに出力 (verbose すぎる場合は None にすると抑制)
    def log_message(self, fmt, *args):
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
        return json.loads(raw) if raw else {}

    # ── GET /api/version ──────────────────────────────────────────────
    def _handle_version(self):
        self._send_json(200, {"version": FAKE_VERSION})

    # ── GET /api/tags ─────────────────────────────────────────────────
    def _handle_tags(self):
        status, body = _backend_request("GET", "/models")
        if status != 200:
            self._send_json(status, {"error": body.decode(errors="replace")})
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

        req = _backend_stream("POST", "/chat/completions", openai_body)

        if streaming:
            self._handle_chat_stream(req)
        else:
            self._handle_chat_nostream(req)

    def _handle_chat_stream(self, req):
        """OpenAI SSE を受け取り Ollama NDJSON にして送出する。"""
        try:
            resp = urllib.request.urlopen(req, timeout=300)
        except urllib.error.HTTPError as e:
            self._send_json(e.code, {"error": e.read().decode(errors="replace")})
            return
        except Exception as e:
            self._send_json(500, {"error": str(e)})
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()

        merger = _ToolCallMerger()
        sent_done = False

        try:
            for raw_line in resp:
                line = raw_line.decode(errors="replace").strip()
                if not line:
                    continue
                if line.startswith("data:"):
                    payload = line[5:].strip()
                else:
                    payload = line

                if payload == "[DONE]":
                    if not sent_done:
                        done_line = json.dumps({
                            "message":           {"role": "assistant", "content": ""},
                            "done":              True,
                            "prompt_eval_count": 0,
                            "eval_count":        0,
                        }) + "\n"
                        self.wfile.write(done_line.encode())
                        self.wfile.flush()
                        sent_done = True
                    break

                try:
                    chunk_data = json.loads(payload)
                except json.JSONDecodeError:
                    continue

                for ndjson_line in merger.feed(chunk_data):
                    self.wfile.write(ndjson_line)
                    self.wfile.flush()
                    if b'"done": true' in ndjson_line or b'"done":true' in ndjson_line:
                        sent_done = True

        except (BrokenPipeError, ConnectionResetError):
            pass

    def _handle_chat_nostream(self, req):
        try:
            resp = urllib.request.urlopen(req, timeout=300)
            status = resp.status
            body = resp.read()
        except urllib.error.HTTPError as e:
            self._send_json(e.code, {"error": e.read().decode(errors="replace")})
            return
        except Exception as e:
            self._send_json(500, {"error": str(e)})
            return

        openai_resp = json.loads(body)
        self._send_json(status, _openai_response_to_ollama(openai_resp))

    # ── POST /api/tokenize ────────────────────────────────────────────
    def _handle_tokenize(self):
        body = self._read_body()
        text = body.get("text", "")
        n = max(1, len(text) // 4)
        self._send_json(200, {"tokens": list(range(n))})

    # ── POST /api/pull ────────────────────────────────────────────────
    def _handle_pull(self):
        """no-op: バックエンドにモデルが既にある前提で即座に success を返す。"""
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

    # ── GET /api/embed ────────────────────────────────────────────────
    def _handle_embed(self):
        body = self._read_body()
        openai_body = {"model": body["model"], "input": body.get("input", "")}
        status, resp_bytes = _backend_request("POST", "/embeddings", openai_body)
        if status != 200:
            self._send_json(status, {"error": resp_bytes.decode(errors="replace")})
            return
        data = json.loads(resp_bytes)
        embeddings = [item["embedding"] for item in data.get("data", [])]
        self._send_json(200, {"embeddings": embeddings})

    # ── POST /api/embeddings ──────────────────────────────────────────
    def _handle_embeddings(self):
        body = self._read_body()
        # prompt (旧 Ollama) → input (OpenAI)
        input_text = body.get("prompt") or body.get("input", "")
        openai_body = {"model": body["model"], "input": input_text}
        status, resp_bytes = _backend_request("POST", "/embeddings", openai_body)
        if status != 200:
            self._send_json(status, {"error": resp_bytes.decode(errors="replace")})
            return
        data = json.loads(resp_bytes)
        items = data.get("data", [])
        embedding = items[0]["embedding"] if items else []
        self._send_json(200, {"embedding": embedding})

    # ── ルーティング ──────────────────────────────────────────────────
    def do_GET(self):
        path = self.path.split("?")[0]
        logger.info(f"GET {path}")
        if path == "/api/version":
            self._handle_version()
        elif path == "/api/tags":
            self._handle_tags()
        elif path == "/api/embed":
            self._handle_embed()
        else:
            logger.warning(f"Unknown GET endpoint: {path}")
            self._send_json(404, {"error": f"unknown endpoint: {path}"})

    def do_POST(self):
        path = self.path.split("?")[0]
        logger.info(f"POST {path}")
        if path == "/api/chat":
            self._handle_chat()
        elif path == "/api/tokenize":
            self._handle_tokenize()
        elif path == "/api/pull":
            self._handle_pull()
        elif path == "/api/embed":
            self._handle_embed()
        elif path == "/api/embeddings":
            self._handle_embeddings()
        else:
            logger.warning(f"Unknown POST endpoint: {path}")
            self._send_json(404, {"error": f"unknown endpoint: {path}"})

    def do_DELETE(self):
        self._send_json(200, {"status": "ok"})


# ─────────────────────────────────────────────
# CLI サブコマンド
# ─────────────────────────────────────────────

def cmd_version():
    print(f"ollama version {FAKE_VERSION}")


def cmd_serve(log_level: str | None = None):
    """Ollama API サーバーを起動"""
    global logger
    
    # ログレベルを更新
    if log_level:
        logger = _setup_logging(log_level)
    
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

    server = HTTPServer((OLLAMA_HOST, OLLAMA_PORT), OllamaProxyHandler)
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
    """バックエンドのモデル一覧を表示する。"""
    status, body = _backend_request("GET", "/models")
    if status != 200:
        print(f"Error: {body.decode(errors='replace')}", file=sys.stderr)
        sys.exit(1)
    data = json.loads(body)
    models = [m["id"] for m in data.get("data", [])]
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

def main():
    args = sys.argv[1:]

    if not args or args[0] in ("-h", "--help"):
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
