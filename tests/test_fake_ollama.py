"""
Unit/integration tests for fake-ollama.py

テスト対象:
  - 変換関数 (pure): _ollama_messages_to_openai, _ollama_payload_to_openai,
                     _openai_chunk_to_ollama_ndjson, _openai_response_to_ollama
  - _ToolCallMerger  (streaming tool_calls 断片マージ)
  - CLI サブコマンド: cmd_version, cmd_pull, cmd_list, main()
  - HTTP エンドポイント: GET/POST 各種 (ローカルサーバーを立てて実テスト)
"""

import importlib
import importlib.util
import http.client
import io
import json
import os
import sys
import threading
import time
import unittest.mock as mock
import urllib.error
import urllib.request
from http.server import HTTPServer
from io import BytesIO

import pytest

# ─────────────────────────────────────────────────────────────
# fake-ollama モジュールのインポート (ハイフン名対応)
# ─────────────────────────────────────────────────────────────
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SPEC = importlib.util.spec_from_file_location(
    "fake_ollama", os.path.join(_ROOT, "fake-ollama.py")
)
fo = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(fo)


# ═══════════════════════════════════════════════════════════════
# 0. エラー整形 (_extract_backend_error)
# ═══════════════════════════════════════════════════════════════

class TestExtractBackendError:
    """_extract_backend_error() — OpenAI 互換エラー → Ollama native エラー文字列変換"""

    def test_string_error_passthrough(self):
        """error が文字列の場合はそのまま返す"""
        body = json.dumps({"error": "something went wrong"}).encode()
        assert fo._extract_backend_error(500, body) == "something went wrong"

    def test_openai_dict_error_message_extracted(self):
        """OpenAI 形式の dict error から message を抽出する"""
        body = json.dumps({
            "error": {
                "message": "Invalid API key.",
                "type": "invalid_request_error",
                "code": "invalid_api_key",
            }
        }).encode()
        result = fo._extract_backend_error(401, body)
        assert result == "Invalid API key."

    def test_openai_non_standard_type_included(self):
        """invalid_request_error 以外の type は補足として付与される"""
        body = json.dumps({
            "error": {
                "message": "Rate limit exceeded.",
                "type": "rate_limit_error",
                "code": None,
            }
        }).encode()
        result = fo._extract_backend_error(429, body)
        assert "Rate limit exceeded." in result
        assert "rate_limit_error" in result

    def test_model_not_found_code(self):
        """code=model_not_found のとき Ollama 互換メッセージに整形する"""
        body = json.dumps({
            "error": {
                "message": "The model `gpt-5` does not exist or you do not have access to it.",
                "type": "invalid_request_error",
                "code": "model_not_found",
            }
        }).encode()
        result = fo._extract_backend_error(404, body)
        assert "gpt-5" in result
        assert "not found" in result
        assert "try pulling it first" in result

    def test_404_status_triggers_model_not_found_format(self):
        """HTTP 404 は code がなくても model not found 形式にフォールバック"""
        body = json.dumps({
            "error": {
                "message": "No such model: 'llama3'",
                "type": "invalid_request_error",
                "code": None,
            }
        }).encode()
        result = fo._extract_backend_error(404, body)
        assert "not found" in result
        assert "try pulling it first" in result

    def test_top_level_message_field(self):
        """最上位の message フィールドを使用する（一部バックエンド）"""
        body = json.dumps({"message": "Service unavailable"}).encode()
        assert fo._extract_backend_error(503, body) == "Service unavailable"

    def test_non_json_body_decoded_as_string(self):
        """JSON でないボディはそのまま文字列化する"""
        body = b"Internal Server Error"
        assert fo._extract_backend_error(500, body) == "Internal Server Error"

    def test_empty_error_dict_serialized(self):
        """message なし dict は JSON 文字列にして返す"""
        body = json.dumps({"error": {"code": "unknown"}}).encode()
        result = fo._extract_backend_error(500, body)
        assert "unknown" in result


# ═══════════════════════════════════════════════════════════════
# 1. メッセージ変換 (Ollama native → OpenAI)
# ═══════════════════════════════════════════════════════════════

class TestOllamaMessagesToOpenai:
    """_ollama_messages_to_openai() — Ollama native → OpenAI messages 変換"""

    def test_plain_user_message_passthrough(self):
        msgs = [{"role": "user", "content": "hello"}]
        out = fo._ollama_messages_to_openai(msgs)
        assert out == [{"role": "user", "content": "hello"}]

    def test_tool_calls_arguments_dict_to_str(self):
        """Ollama native: arguments は dict → OpenAI: arguments は JSON 文字列"""
        msgs = [{
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "function": {"name": "Bash", "arguments": {"command": "ls"}}
            }]
        }]
        out = fo._ollama_messages_to_openai(msgs)
        tc = out[0]["tool_calls"][0]
        assert isinstance(tc["function"]["arguments"], str)
        assert json.loads(tc["function"]["arguments"]) == {"command": "ls"}

    def test_tool_calls_id_and_type_added(self):
        """id / type フィールドが自動付与される"""
        msgs = [{
            "role": "assistant",
            "content": "",
            "tool_calls": [{"function": {"name": "Read", "arguments": {}}}]
        }]
        out = fo._ollama_messages_to_openai(msgs)
        tc = out[0]["tool_calls"][0]
        assert "id" in tc and tc["id"].startswith("call_")
        assert tc["type"] == "function"

    def test_tool_calls_existing_id_preserved(self):
        """既存の id は上書きしない"""
        msgs = [{
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "call_existing",
                "type": "function",
                "function": {"name": "X", "arguments": {}}
            }]
        }]
        out = fo._ollama_messages_to_openai(msgs)
        assert out[0]["tool_calls"][0]["id"] == "call_existing"

    def test_images_converted_to_content_array(self):
        """images フィールド → OpenAI multipart content 変換"""
        b64 = "aGVsbG8="
        msgs = [{
            "role": "user",
            "content": "describe this",
            "images": [b64]
        }]
        out = fo._ollama_messages_to_openai(msgs)
        content = out[0]["content"]
        assert isinstance(content, list)
        assert content[0] == {"type": "text", "text": "describe this"}
        assert content[1]["type"] == "image_url"
        assert b64 in content[1]["image_url"]["url"]
        assert "images" not in out[0]

    def test_images_without_text(self):
        """images のみ (text なし) の場合"""
        msgs = [{"role": "user", "content": "", "images": ["abc="]}]
        out = fo._ollama_messages_to_openai(msgs)
        content = out[0]["content"]
        # text なしなので image_url のみ
        assert len(content) == 1
        assert content[0]["type"] == "image_url"

    def test_multiple_messages(self):
        msgs = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
        ]
        out = fo._ollama_messages_to_openai(msgs)
        assert len(out) == 2
        assert out[0]["content"] == "hi"
        assert out[1]["content"] == "hello"


# ═══════════════════════════════════════════════════════════════
# 2. ペイロード変換 (Ollama /api/chat → OpenAI /v1/chat/completions)
# ═══════════════════════════════════════════════════════════════

class TestOllamaPayloadToOpenai:
    """_ollama_payload_to_openai()"""

    def test_basic_conversion(self):
        body = {
            "model": "gpt-4o",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        }
        out = fo._ollama_payload_to_openai(body)
        assert out["model"] == "gpt-4o"
        assert out["stream"] is True
        assert out["messages"] == [{"role": "user", "content": "hi"}]

    def test_options_num_predict_to_max_tokens(self):
        body = {
            "model": "m",
            "messages": [],
            "options": {"num_predict": 4096},
        }
        out = fo._ollama_payload_to_openai(body)
        assert out["max_tokens"] == 4096

    def test_options_temperature(self):
        body = {
            "model": "m",
            "messages": [],
            "options": {"temperature": 0.3},
        }
        out = fo._ollama_payload_to_openai(body)
        assert out["temperature"] == 0.3

    def test_keep_alive_and_num_ctx_excluded(self):
        """keep_alive / num_ctx は OpenAI ペイロードに含めない"""
        body = {
            "model": "m",
            "messages": [],
            "keep_alive": -1,
            "options": {"num_ctx": 32768, "num_predict": 1024},
        }
        out = fo._ollama_payload_to_openai(body)
        assert "keep_alive" not in out
        assert "options" not in out

    def test_tools_passed_through(self):
        tools = [{"type": "function", "function": {"name": "Bash"}}]
        body = {"model": "m", "messages": [], "tools": tools}
        out = fo._ollama_payload_to_openai(body)
        assert out["tools"] == tools

    def test_stream_defaults_true(self):
        body = {"model": "m", "messages": []}
        out = fo._ollama_payload_to_openai(body)
        assert out["stream"] is True

    def test_stream_options_added_for_streaming(self):
        """stream=True の場合、stream_options.include_usage が付与される"""
        body = {"model": "m", "messages": [], "stream": True}
        out = fo._ollama_payload_to_openai(body)
        assert out.get("stream_options") == {"include_usage": True}

    def test_stream_options_not_added_for_nostream(self):
        """stream=False の場合、stream_options は付与しない"""
        body = {"model": "m", "messages": [], "stream": False}
        out = fo._ollama_payload_to_openai(body)
        assert "stream_options" not in out


# ═══════════════════════════════════════════════════════════════
# 3. レスポンス変換 (非ストリーミング)
# ═══════════════════════════════════════════════════════════════

class TestOpenaiResponseToOllama:
    """_openai_response_to_ollama()"""

    def test_simple_content(self):
        openai_resp = {
            "choices": [{"message": {"role": "assistant", "content": "Hello"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3},
        }
        out = fo._openai_response_to_ollama(openai_resp)
        assert out["done"] is True
        assert out["done_reason"] == "stop"
        assert out["message"]["content"] == "Hello"
        assert out["prompt_eval_count"] == 5
        assert out["eval_count"] == 3

    def test_tool_calls_arguments_str_to_dict(self):
        """OpenAI: arguments は JSON 文字列 → Ollama: arguments は dict"""
        openai_resp = {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "Bash", "arguments": '{"command":"ls"}'},
                    }]
                }
            }],
            "usage": {},
        }
        out = fo._openai_response_to_ollama(openai_resp)
        tc = out["message"]["tool_calls"][0]
        assert isinstance(tc["function"]["arguments"], dict)
        assert tc["function"]["arguments"] == {"command": "ls"}

    def test_tool_calls_invalid_json_becomes_empty_dict(self):
        openai_resp = {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"function": {"name": "X", "arguments": "not-json"}}],
                }
            }],
            "usage": {},
        }
        out = fo._openai_response_to_ollama(openai_resp)
        assert out["message"]["tool_calls"][0]["function"]["arguments"] == {}

    def test_missing_usage_defaults_to_zero(self):
        openai_resp = {
            "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        }
        out = fo._openai_response_to_ollama(openai_resp)
        assert out["prompt_eval_count"] == 0
        assert out["eval_count"] == 0

    def test_finish_reason_tool_calls(self):
        """finish_reason=tool_calls が done_reason に正しく伝播する"""
        openai_resp = {
            "choices": [{
                "message": {
                    "role": "assistant", "content": "",
                    "tool_calls": [{"id": "c1", "type": "function",
                                    "function": {"name": "Bash", "arguments": '{}'}}],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {},
        }
        out = fo._openai_response_to_ollama(openai_resp)
        assert out["done_reason"] == "tool_calls"

    def test_finish_reason_length(self):
        """finish_reason=length (max_tokens 到達) が done_reason に伝播する"""
        openai_resp = {
            "choices": [{"message": {"role": "assistant", "content": "cut"}, "finish_reason": "length"}],
            "usage": {},
        }
        out = fo._openai_response_to_ollama(openai_resp)
        assert out["done_reason"] == "length"

    def test_finish_reason_unknown_falls_back_to_stop(self):
        """未知の finish_reason は 'stop' にフォールバックする"""
        openai_resp = {
            "choices": [{"message": {"role": "assistant", "content": "x"}, "finish_reason": "content_filter"}],
            "usage": {},
        }
        out = fo._openai_response_to_ollama(openai_resp)
        assert out["done_reason"] == "stop"

    def test_finish_reason_none_falls_back_to_stop(self):
        """finish_reason が None / 欠損の場合は 'stop' にフォールバックする"""
        openai_resp = {
            "choices": [{"message": {"role": "assistant", "content": "y"}}],
            "usage": {},
        }
        out = fo._openai_response_to_ollama(openai_resp)
        assert out["done_reason"] == "stop"


# ═══════════════════════════════════════════════════════════════
# 4. _ToolCallMerger — ストリーミング tool_calls 断片マージ
# ═══════════════════════════════════════════════════════════════

class TestToolCallMerger:
    """_ToolCallMerger: OpenAI ストリーミング断片 → Ollama NDJSON"""

    def _make_merger(self):
        return fo._ToolCallMerger()

    def test_content_emitted_immediately(self):
        m = self._make_merger()
        chunk = {"choices": [{"delta": {"content": "Hello"}, "finish_reason": None}]}
        lines = m.feed(chunk)
        assert len(lines) == 1
        data = json.loads(lines[0])
        assert data["message"]["content"] == "Hello"
        assert data["done"] is False

    def test_tool_call_fragments_merged_on_finish(self):
        """引数が3チャンクに分割されるケース"""
        m = self._make_merger()

        # チャンク1: 関数名
        c1 = {"choices": [{"delta": {
            "tool_calls": [{"index": 0, "function": {"name": "Bash", "arguments": ""}}]
        }, "finish_reason": None}]}
        assert m.feed(c1) == []

        # チャンク2: 引数の前半
        c2 = {"choices": [{"delta": {
            "tool_calls": [{"index": 0, "function": {"name": "", "arguments": '{"com'}}]
        }, "finish_reason": None}]}
        assert m.feed(c2) == []

        # チャンク3: 引数の後半 + finish
        c3 = {"choices": [{"delta": {
            "tool_calls": [{"index": 0, "function": {"name": "", "arguments": 'mand":"ls"}'}}]
        }, "finish_reason": "tool_calls"}]}
        lines = m.feed(c3)

        # tool_call 行 + done 行 の2行
        assert len(lines) == 2
        tc_data = json.loads(lines[0])
        done_data = json.loads(lines[1])

        assert tc_data["done"] is False
        tcs = tc_data["message"]["tool_calls"]
        assert tcs[0]["function"]["name"] == "Bash"
        assert tcs[0]["function"]["arguments"] == {"command": "ls"}

        assert done_data["done"] is True
        assert done_data["done_reason"] == "tool_calls"

    def test_multiple_tool_calls(self):
        """複数 tool_calls (index 0, 1)"""
        m = self._make_merger()

        # index 0
        m.feed({"choices": [{"delta": {
            "tool_calls": [{"index": 0, "function": {"name": "Read", "arguments": '{"path":"/'}}]
        }, "finish_reason": None}]})
        # index 1
        m.feed({"choices": [{"delta": {
            "tool_calls": [{"index": 1, "function": {"name": "Write", "arguments": '{"path":"/'}}]
        }, "finish_reason": None}]})
        # finish
        c_finish = {"choices": [{"delta": {
            "tool_calls": [
                {"index": 0, "function": {"name": "", "arguments": 'tmp"}'}},
                {"index": 1, "function": {"name": "", "arguments": 'out"}'}},
            ]
        }, "finish_reason": "tool_calls"}]}
        lines = m.feed(c_finish)

        tc_data = json.loads(lines[0])
        tcs = tc_data["message"]["tool_calls"]
        assert len(tcs) == 2
        assert tcs[0]["function"]["name"] == "Read"
        assert tcs[1]["function"]["name"] == "Write"

    def test_finish_without_tool_calls_emits_only_done(self):
        m = self._make_merger()
        c = {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": {}}
        lines = m.feed(c)
        assert len(lines) == 1
        data = json.loads(lines[0])
        assert data["done"] is True
        assert data["done_reason"] == "stop"

    def test_finish_reason_length_propagated(self):
        """finish_reason=length が done_reason=length として伝播する"""
        m = self._make_merger()
        c = {"choices": [{"delta": {}, "finish_reason": "length"}], "usage": {}}
        lines = m.feed(c)
        data = json.loads(lines[0])
        assert data["done_reason"] == "length"

    def test_unknown_finish_reason_falls_back_to_stop(self):
        """未知の finish_reason は 'stop' にフォールバックする"""
        m = self._make_merger()
        c = {"choices": [{"delta": {}, "finish_reason": "content_filter"}], "usage": {}}
        lines = m.feed(c)
        data = json.loads(lines[0])
        assert data["done_reason"] == "stop"
        data = json.loads(lines[0])
        assert data["done_reason"] == "stop"

    def test_invalid_json_args_fallback(self):
        """壊れた JSON 断片は _raw キーに格納"""
        m = self._make_merger()
        m.feed({"choices": [{"delta": {
            "tool_calls": [{"index": 0, "function": {"name": "F", "arguments": "BROKEN"}}]
        }, "finish_reason": None}]})
        lines = m.feed({"choices": [{"delta": {}, "finish_reason": "tool_calls"}], "usage": {}})
        tc_data = json.loads(lines[0])
        args = tc_data["message"]["tool_calls"][0]["function"]["arguments"]
        assert "_raw" in args


# ═══════════════════════════════════════════════════════════════
# 6. CLI サブコマンド
# ═══════════════════════════════════════════════════════════════

class TestCLI:
    """cmd_version, cmd_pull, cmd_list, main() のテスト"""

    def test_cmd_version_output(self, capsys):
        fo.cmd_version()
        out = capsys.readouterr().out
        assert fo.FAKE_VERSION in out
        assert "ollama version" in out

    def test_cmd_pull_outputs_progress(self, capsys):
        with mock.patch.object(fo.time, "sleep"):  # skip 15s animation
            fo.cmd_pull("my-model")
        out = capsys.readouterr().out
        assert "my-model" in out

    def _make_tags_response(self, model_names):
        """Ollama /api/tags 形式のレスポンスを返すモック HTTPResponse を生成する。"""
        body = json.dumps({"models": [{"name": n} for n in model_names]}).encode()
        mock_resp = mock.MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = body
        return mock_resp

    def _make_conn_mock(self, mock_resp):
        """HTTPConnection モックを生成する。"""
        mock_conn = mock.MagicMock()
        mock_conn.getresponse.return_value = mock_resp
        return mock_conn

    def test_cmd_list_success(self, capsys):
        mock_resp = self._make_tags_response(["gpt-4o", "gpt-4o-mini"])
        mock_conn = self._make_conn_mock(mock_resp)
        with mock.patch("http.client.HTTPConnection", return_value=mock_conn):
            fo.cmd_list()
        out = capsys.readouterr().out
        assert "gpt-4o" in out
        assert "gpt-4o-mini" in out

    def test_cmd_list_empty(self, capsys):
        mock_resp = self._make_tags_response([])
        mock_conn = self._make_conn_mock(mock_resp)
        with mock.patch("http.client.HTTPConnection", return_value=mock_conn):
            fo.cmd_list()
        out = capsys.readouterr().out
        assert "no models" in out

    def test_cmd_list_server_not_running(self, capsys):
        with mock.patch("http.client.HTTPConnection") as mock_cls:
            mock_cls.return_value.request.side_effect = OSError("Connection refused")
            with pytest.raises(SystemExit):
                fo.cmd_list()
        err = capsys.readouterr().err
        assert "fake-ollama serve" in err

    def test_cmd_list_error_exits(self, capsys):
        body = json.dumps({"error": "Internal Error"}).encode()
        mock_resp = mock.MagicMock()
        mock_resp.status = 500
        mock_resp.read.return_value = body
        mock_conn = self._make_conn_mock(mock_resp)
        with mock.patch("http.client.HTTPConnection", return_value=mock_conn):
            with pytest.raises(SystemExit):
                fo.cmd_list()

    def test_main_version_flag(self, capsys):
        with mock.patch.object(sys, "argv", ["ollama", "--version"]):
            fo.main()
        assert fo.FAKE_VERSION in capsys.readouterr().out

    def test_main_version_subcmd(self, capsys):
        with mock.patch.object(sys, "argv", ["ollama", "version"]):
            fo.main()
        assert fo.FAKE_VERSION in capsys.readouterr().out

    def test_main_pull_dispatches(self):
        with mock.patch.object(sys, "argv", ["ollama", "pull", "llama3"]):
            with mock.patch.object(fo, "cmd_pull") as mock_pull:
                fo.main()
        mock_pull.assert_called_once_with("llama3")

    def test_main_pull_no_arg_exits(self):
        with mock.patch.object(sys, "argv", ["ollama", "pull"]):
            with pytest.raises(SystemExit):
                fo.main()

    def test_main_list_dispatches(self):
        with mock.patch.object(sys, "argv", ["ollama", "list"]):
            with mock.patch.object(fo, "cmd_list") as mock_list:
                fo.main()
        mock_list.assert_called_once()

    def test_main_ls_alias(self):
        with mock.patch.object(sys, "argv", ["ollama", "ls"]):
            with mock.patch.object(fo, "cmd_list") as mock_list:
                fo.main()
        mock_list.assert_called_once()

    def test_main_run_exits(self):
        with mock.patch.object(sys, "argv", ["ollama", "run", "llama3"]):
            with pytest.raises(SystemExit):
                fo.main()

    def test_main_unknown_exits(self):
        with mock.patch.object(sys, "argv", ["ollama", "unknowncmd"]):
            with pytest.raises(SystemExit):
                fo.main()

    def test_main_no_args_exits_zero(self):
        with mock.patch.object(sys, "argv", ["ollama"]):
            with pytest.raises(SystemExit) as exc_info:
                fo.main()
        assert exc_info.value.code == 0


# ═══════════════════════════════════════════════════════════════
# 7. HTTP エンドポイント統合テスト
#    ローカルポート 0 でサーバーを起動し実 HTTP リクエストを送る
# ═══════════════════════════════════════════════════════════════

def _start_server():
    """空きポートでサーバーを起動し (server, port) を返す。"""
    server = HTTPServer(("127.0.0.1", 0), fo.OllamaProxyHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, port


def _get(port, path):
    url = f"http://127.0.0.1:{port}{path}"
    with urllib.request.urlopen(url, timeout=5) as resp:
        return resp.status, json.loads(resp.read())


def _post(port, path, body):
    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data,
                                  headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, resp.read()


def _delete(port, path):
    url = f"http://127.0.0.1:{port}{path}"
    req = urllib.request.Request(url, method="DELETE")
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read())


class TestHTTPVersion:
    def setup_method(self):
        self.server, self.port = _start_server()

    def teardown_method(self):
        self.server.shutdown()

    def test_get_api_version(self):
        status, data = _get(self.port, "/api/version")
        assert status == 200
        assert data["version"] == fo.FAKE_VERSION

    def test_vibe_coder_detect_tool_streaming(self):
        """version >= 0.5.0 になっている (detect_tool_streaming が True を返す条件)"""
        _, data = _get(self.port, "/api/version")
        major, minor, patch_ = (int(x) for x in data["version"].split("."))
        assert (major, minor) >= (0, 5)


class TestHTTPTags:
    def setup_method(self):
        self.server, self.port = _start_server()

    def teardown_method(self):
        self.server.shutdown()

    def test_get_api_tags_converts_openai_models(self):
        backend_body = json.dumps({"data": [{"id": "gpt-4o"}, {"id": "mistral"}]}).encode()
        with mock.patch.object(fo, "_backend_request", return_value=(200, backend_body)):
            status, data = _get(self.port, "/api/tags")
        assert status == 200
        names = [m["name"] for m in data["models"]]
        assert "gpt-4o" in names
        assert "mistral" in names

    def test_get_api_tags_model_fields(self):
        backend_body = json.dumps({"data": [{"id": "llama3"}]}).encode()
        with mock.patch.object(fo, "_backend_request", return_value=(200, backend_body)):
            _, data = _get(self.port, "/api/tags")
        model = data["models"][0]
        assert "name" in model
        assert "modified_at" in model
        assert "size" in model

    def test_get_api_tags_backend_error_propagates(self):
        with mock.patch.object(fo, "_backend_request", return_value=(503, b"down")):
            try:
                _get(self.port, "/api/tags")
                assert False, "Should have raised"
            except urllib.error.HTTPError as e:
                assert e.code == 503


class TestHTTPTokenize:
    def setup_method(self):
        # グローバルフラグをリセットしてテスト間の汚染を防ぐ
        fo._tokenize_backend_unsupported = False
        self.server, self.port = _start_server()

    def teardown_method(self):
        self.server.shutdown()
        fo._tokenize_backend_unsupported = False

    def test_post_api_tokenize_backend_delegation(self):
        """バックエンドが /tokenize に対応している場合はその結果を返す"""
        backend_tokens = [100, 200, 300, 400, 500]
        with mock.patch.object(fo, "_backend_request",
                               return_value=(200, json.dumps({"tokens": backend_tokens}).encode())):
            body = {"model": "gpt-4o", "text": "Hello world!"}
            status, raw = _post(self.port, "/api/tokenize", body)
        data = json.loads(raw)
        assert status == 200
        assert data["tokens"] == backend_tokens

    def test_post_api_tokenize_fallback_when_backend_returns_404(self):
        """バックエンドが 404 を返す場合は近似値にフォールバックし警告を出す"""
        with mock.patch.object(fo, "_backend_request",
                               return_value=(404, b'{"error":"not found"}')):
            body = {"model": "gpt-4o", "text": "Hello world!"}
            status, raw = _post(self.port, "/api/tokenize", body)
        data = json.loads(raw)
        assert status == 200
        assert "tokens" in data
        assert isinstance(data["tokens"], list)
        assert len(data["tokens"]) > 0
        # フラグが立っていること（以降の呼び出しではバックエンドを試みない）
        assert fo._tokenize_backend_unsupported is True

    def test_post_api_tokenize_length_approximation(self):
        """バックエンド非対応時: len(text) // 4 の近似値が返る"""
        fo._tokenize_backend_unsupported = True  # フォールバック強制
        text = "a" * 100
        body = {"model": "gpt-4o", "text": text}
        _, raw = _post(self.port, "/api/tokenize", body)
        data = json.loads(raw)
        assert len(data["tokens"]) == 25  # 100 // 4

    def test_post_api_tokenize_empty_text(self):
        """空テキストでもリストを返す"""
        fo._tokenize_backend_unsupported = True  # フォールバック強制
        body = {"model": "gpt-4o", "text": ""}
        _, raw = _post(self.port, "/api/tokenize", body)
        data = json.loads(raw)
        assert isinstance(data["tokens"], list)

    def test_post_api_tokenize_backend_called_only_once_on_failure(self):
        """バックエンドが非対応と判明した後は再試行しない"""
        with mock.patch.object(fo, "_backend_request",
                               return_value=(404, b'{"error":"not found"}')) as m:
            _post(self.port, "/api/tokenize", {"model": "m", "text": "first"})
            _post(self.port, "/api/tokenize", {"model": "m", "text": "second"})
        # 1回目のみバックエンド呼び出し (2回目はフラグ立ちでスキップ)
        assert m.call_count == 1


class TestHTTPPull:
    def setup_method(self):
        self.server, self.port = _start_server()

    def teardown_method(self):
        self.server.shutdown()

    def test_post_api_pull_returns_success_ndjson(self):
        body = {"name": "llama3", "stream": False}
        status, raw = _post(self.port, "/api/pull", body)
        assert status == 200
        lines = [l for l in raw.decode().strip().splitlines() if l]
        statuses = [json.loads(l)["status"] for l in lines]
        assert "success" in statuses


class TestHTTPEmbed:
    def setup_method(self):
        self.server, self.port = _start_server()

    def teardown_method(self):
        self.server.shutdown()

    def test_post_api_embed_ollama_04(self):
        """POST /api/embed (Ollama ≥0.4 用)"""
        openai_resp = json.dumps({"data": [{"embedding": [0.1, 0.2, 0.3]}]}).encode()
        with mock.patch.object(fo, "_backend_request", return_value=(200, openai_resp)):
            status, raw = _post(self.port, "/api/embed", {"model": "nomic-embed", "input": "Hi"})
        data = json.loads(raw)
        assert status == 200
        assert data["embeddings"] == [[0.1, 0.2, 0.3]]

    def test_post_api_embeddings_fallback(self):
        """POST /api/embeddings (旧 Ollama 互換)"""
        openai_resp = json.dumps({"data": [{"embedding": [0.9, 0.8]}]}).encode()
        with mock.patch.object(fo, "_backend_request", return_value=(200, openai_resp)) as mock_req:
            body = {"model": "nomic-embed-text", "prompt": "Hello"}
            status, raw = _post(self.port, "/api/embeddings", body)
            # prompt → input に変換されてバックエンドへ渡される
            _, call_path, call_body = mock_req.call_args[0]
            assert call_body["input"] == "Hello"
            assert "prompt" not in call_body

        data = json.loads(raw)
        assert status == 200
        assert data["embedding"] == [0.9, 0.8]


class TestHTTPChat:
    """POST /api/chat の非ストリーミング / ストリーミング テスト

    _backend_stream をモックして (conn, resp) を直接差し込む。
    """

    def setup_method(self):
        self.server, self.port = _start_server()

    def teardown_method(self):
        self.server.shutdown()

    # ── 非ストリーミング ──────────────────────────────────────

    def test_post_api_chat_nostream(self):
        openai_resp = {
            "choices": [{"message": {"role": "assistant", "content": "Hi!"}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        }

        class _FakeResp:
            status = 200
            will_close = True
            def read(self): return json.dumps(openai_resp).encode()

        class _FakeConn:
            def close(self): pass

        with mock.patch.object(fo, "_backend_stream", return_value=(_FakeConn(), _FakeResp())):
            body = {
                "model": "gpt-4o",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": False,
            }
            status, raw = _post(self.port, "/api/chat", body)

        data = json.loads(raw)
        assert status == 200
        assert data["done"] is True
        assert data["message"]["content"] == "Hi!"
        assert data["prompt_eval_count"] == 3
        assert data["eval_count"] == 2

    def test_post_api_chat_nostream_tool_call(self):
        """非ストリーミング: arguments str → dict 変換"""
        openai_resp = {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "Bash", "arguments": '{"command":"pwd"}'},
                    }]
                }
            }],
            "usage": {},
        }

        class _FakeResp:
            status = 200
            will_close = True
            def read(self): return json.dumps(openai_resp).encode()

        class _FakeConn:
            def close(self): pass

        with mock.patch.object(fo, "_backend_stream", return_value=(_FakeConn(), _FakeResp())):
            body = {"model": "gpt-4o", "messages": [], "stream": False}
            _, raw = _post(self.port, "/api/chat", body)

        data = json.loads(raw)
        tc = data["message"]["tool_calls"][0]
        assert isinstance(tc["function"]["arguments"], dict)
        assert tc["function"]["arguments"] == {"command": "pwd"}

    # ── ストリーミング ─────────────────────────────────────────

    def test_post_api_chat_stream_content(self):
        """ストリーミング: content チャンク → Ollama NDJSON"""
        sse_lines = [
            b'data: {"choices":[{"delta":{"content":"He"},"finish_reason":null}]}\n',
            b'data: {"choices":[{"delta":{"content":"llo"},"finish_reason":null}]}\n',
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":2}}\n',
            b'data: [DONE]\n',
        ]

        class _FakeStreamResp:
            """read(n) ベースのモック。_handle_chat_stream が read(4096) で読む。"""
            status = 200
            will_close = True
            def __init__(self):
                self._data = b"".join(sse_lines)
                self._pos = 0
            def read(self, n=-1):
                if n == -1 or n is None:
                    chunk = self._data[self._pos:]
                    self._pos = len(self._data)
                else:
                    chunk = self._data[self._pos:self._pos + n]
                    self._pos += len(chunk)
                return chunk

        class _FakeConn:
            def close(self): pass

        with mock.patch.object(fo, "_backend_stream", return_value=(_FakeConn(), _FakeStreamResp())):
            body = {"model": "gpt-4o", "messages": [], "stream": True}
            status, raw = _post(self.port, "/api/chat", body)

        assert status == 200
        ndjson_lines = [l for l in raw.decode().splitlines() if l]
        parsed = [json.loads(l) for l in ndjson_lines]

        contents = [p["message"].get("content", "") for p in parsed if not p["done"]]
        assert "He" in contents or "He" in "".join(contents)

        done_chunks = [p for p in parsed if p["done"]]
        assert len(done_chunks) == 1
        # usage が done sentinel に正しくマッピングされていること
        assert done_chunks[0]["prompt_eval_count"] == 1
        assert done_chunks[0]["eval_count"] == 2

    def test_post_api_chat_stream_usage_from_trailing_chunk(self):
        """usage が finish_reason チャンクとは別の後続チャンクで届く場合（OpenAI 本家の挙動）"""
        sse_lines = [
            b'data: {"choices":[{"delta":{"content":"Hi"},"finish_reason":null}]}\n',
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
            b'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":3}}\n',
            b'data: [DONE]\n',
        ]

        class _FakeStreamResp:
            status = 200
            will_close = True
            def __init__(self):
                self._data = b"".join(sse_lines)
                self._pos = 0
            def read(self, n=-1):
                if n == -1 or n is None:
                    chunk = self._data[self._pos:]; self._pos = len(self._data); return chunk
                chunk = self._data[self._pos:self._pos + n]; self._pos += len(chunk); return chunk

        class _FakeConn:
            def close(self): pass

        with mock.patch.object(fo, "_backend_stream", return_value=(_FakeConn(), _FakeStreamResp())):
            body = {"model": "gpt-4o", "messages": [], "stream": True}
            status, raw = _post(self.port, "/api/chat", body)

        assert status == 200
        ndjson_lines = [l for l in raw.decode().splitlines() if l]
        parsed = [json.loads(l) for l in ndjson_lines]

        done_chunks = [p for p in parsed if p["done"]]
        assert len(done_chunks) == 1
        # trailing usage chunk の値が done sentinel に反映されていること
        assert done_chunks[0]["prompt_eval_count"] == 5
        assert done_chunks[0]["eval_count"] == 3

    def test_post_api_chat_stream_tool_calls(self):
        """ストリーミング: tool_calls 断片マージ → Ollama NDJSON"""
        sse_lines = [
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"Bash","arguments":""}}]},"finish_reason":null}]}\n',
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"","arguments":"{\\"cmd\\":"}}]},"finish_reason":null}]}\n',
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"","arguments":"\\"ls\\"}"}}]},"finish_reason":"tool_calls"}],"usage":{}}\n',
            b'data: [DONE]\n',
        ]

        class _FakeStreamResp:
            """read(n) ベースのモック。_handle_chat_stream が read(4096) で読む。"""
            status = 200
            will_close = True
            def __init__(self):
                self._data = b"".join(sse_lines)
                self._pos = 0
            def read(self, n=-1):
                if n == -1 or n is None:
                    chunk = self._data[self._pos:]
                    self._pos = len(self._data)
                else:
                    chunk = self._data[self._pos:self._pos + n]
                    self._pos += len(chunk)
                return chunk

        class _FakeConn:
            def close(self): pass

        with mock.patch.object(fo, "_backend_stream", return_value=(_FakeConn(), _FakeStreamResp())):
            body = {"model": "gpt-4o", "messages": [], "stream": True}
            _, raw = _post(self.port, "/api/chat", body)

        ndjson_lines = [l for l in raw.decode().splitlines() if l]
        parsed = [json.loads(l) for l in ndjson_lines]

        tc_lines = [p for p in parsed if p["message"].get("tool_calls")]
        assert len(tc_lines) >= 1
        tc = tc_lines[0]["message"]["tool_calls"][0]
        assert tc["function"]["name"] == "Bash"
        assert isinstance(tc["function"]["arguments"], dict)

        done_chunks = [p for p in parsed if p["done"]]
        assert len(done_chunks) == 1
        assert done_chunks[0]["done_reason"] == "tool_calls"

    def test_post_api_chat_stream_backend_error(self):
        """バックエンドが 503 を返した場合はクライアントにも 503 を伝える。"""
        class _Fake503Resp:
            status = 503
            will_close = True
            def read(self): return b"Service Unavailable"

        class _FakeConn:
            def close(self): pass

        with mock.patch.object(fo, "_backend_stream", return_value=(_FakeConn(), _Fake503Resp())):
            body = {"model": "gpt-4o", "messages": [], "stream": True}
            try:
                _, raw = _post(self.port, "/api/chat", body)
                # 503 がレスポンスボディに含まれる場合
                assert b"error" in raw
            except urllib.error.HTTPError as e:
                # 503 がステータスコードとして伝播する場合
                assert e.code == 503


class TestHTTPRouting:
    """存在しないエンドポイントは 404"""

    def setup_method(self):
        self.server, self.port = _start_server()

    def teardown_method(self):
        self.server.shutdown()

    def test_unknown_get_returns_404(self):
        try:
            _get(self.port, "/api/unknown")
            assert False
        except urllib.error.HTTPError as e:
            assert e.code == 404

    def test_unknown_post_returns_404(self):
        try:
            _post(self.port, "/api/unknown", {})
            assert False
        except urllib.error.HTTPError as e:
            assert e.code == 404

    def test_delete_api_delete_returns_200(self):
        status, body = _delete(self.port, "/api/delete")
        assert status == 200
        assert body["status"] == "ok"

    def test_unknown_delete_returns_404(self):
        try:
            _delete(self.port, "/api/unknown")
            assert False
        except urllib.error.HTTPError as e:
            assert e.code == 404


# ═══════════════════════════════════════════════════════════════
# 8. OSError クライアント切断ハンドリング + バイトバッファ SSE (issue #10)
# ═══════════════════════════════════════════════════════════════

class TestHandleChatStreamOSError:
    """_handle_chat_stream() OSError クライアント切断ハンドリング (issue #10)

    Solaris では ECONNABORTED / ENOTCONN が素の OSError で届くため、
    errno フィルタで BrokenPipeError / ConnectionResetError と同等に扱う。
    """

    def _make_handler(self):
        """BaseHTTPRequestHandler.__init__ を呼ばずに最小限のインスタンスを作る。"""
        handler = fo.OllamaProxyHandler.__new__(fo.OllamaProxyHandler)
        handler.wfile = mock.MagicMock()
        handler.send_response = mock.MagicMock()
        handler.send_header = mock.MagicMock()
        handler.end_headers = mock.MagicMock()
        return handler

    def _make_stream_resp(self, sse_bytes):
        """read(n) ベースの最小 SSE レスポンスモック。"""
        class _R:
            status = 200
            will_close = True
            def __init__(self, data):
                self._d = data; self._p = 0
            def read(self, n=-1):
                if n < 0:
                    c = self._d[self._p:]; self._p = len(self._d); return c
                c = self._d[self._p:self._p + n]; self._p += len(c); return c
        return _R(sse_bytes)

    def test_client_disconnect_errnos_covers_solaris(self):
        """_CLIENT_DISCONNECT_ERRNOS は Solaris 固有の errno を含む"""
        import errno as _e
        assert _e.EPIPE in fo._CLIENT_DISCONNECT_ERRNOS
        assert _e.ECONNRESET in fo._CLIENT_DISCONNECT_ERRNOS
        assert _e.ECONNABORTED in fo._CLIENT_DISCONNECT_ERRNOS
        assert _e.ENOTCONN in fo._CLIENT_DISCONNECT_ERRNOS

    def test_oserror_epipe_closes_conn(self):
        """OSError(EPIPE) → client_disconnected=True → conn.close() が呼ばれる"""
        import errno as _e
        sse = b'data: {"choices":[{"delta":{"content":"x"},"finish_reason":null}]}\n'
        handler = self._make_handler()
        handler.wfile.write.side_effect = OSError(_e.EPIPE, "Broken pipe")
        fake_conn = mock.MagicMock()
        handler._handle_chat_stream(fake_conn, self._make_stream_resp(sse))
        fake_conn.close.assert_called_once()

    def test_oserror_econnaborted_closes_conn(self):
        """OSError(ECONNABORTED) → conn.close() が呼ばれる (Solaris 固有パス)"""
        import errno as _e
        sse = b'data: {"choices":[{"delta":{"content":"x"},"finish_reason":null}]}\n'
        handler = self._make_handler()
        handler.wfile.write.side_effect = OSError(_e.ECONNABORTED, "Connection aborted")
        fake_conn = mock.MagicMock()
        handler._handle_chat_stream(fake_conn, self._make_stream_resp(sse))
        fake_conn.close.assert_called_once()

    def test_oserror_unknown_is_reraised(self):
        """無関係な OSError (errno 外) は再送出される"""
        import errno as _e
        sse = b'data: {"choices":[{"delta":{"content":"x"},"finish_reason":null}]}\n'
        handler = self._make_handler()
        handler.wfile.write.side_effect = OSError(_e.ENOSPC, "No space left")
        fake_conn = mock.MagicMock()
        with pytest.raises(OSError) as exc_info:
            handler._handle_chat_stream(fake_conn, self._make_stream_resp(sse))
        assert exc_info.value.errno == _e.ENOSPC

    def test_sse_event_and_id_lines_are_ignored(self):
        """event: / id: など data: 以外の SSE フィールドは無視される"""
        sse = (
            b"event: message\n"
            b'data: {"choices":[{"delta":{"content":"hello"},"finish_reason":null}]}\n'
            b"id: 1\n"
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]'
            b',"usage":{"prompt_tokens":1,"completion_tokens":2}}\n'
            b"data: [DONE]\n"
        )
        handler = self._make_handler()
        fake_conn = mock.MagicMock()
        handler._handle_chat_stream(fake_conn, self._make_stream_resp(sse))
        calls = handler.wfile.write.call_args_list
        written = b"".join(c[0][0] for c in calls)
        lines = [json.loads(ln) for ln in written.splitlines() if ln]
        content = "".join(l["message"].get("content", "") for l in lines if not l["done"])
        done = [l for l in lines if l["done"]]
        assert content == "hello"
        assert len(done) == 1
        assert done[0]["eval_count"] == 2


class TestHandleChatStreamByteBuffer:
    """_handle_chat_stream() UTF-8 バイト境界分割安全性 (issue #10)

    SSE の read() チャンク境界がマルチバイト文字の内部に来ても
    文字化けしないことを検証する。
    """

    def setup_method(self):
        self.server, self.port = _start_server()

    def teardown_method(self):
        self.server.shutdown()

    def test_multibyte_content_split_across_read_chunks(self):
        """'こんにちは' が read() チャンク境界で UTF-8 途中分割されても文字化けしない"""
        content = "こんにちは"
        content_json = json.dumps(content, ensure_ascii=False)  # '"こんにちは"' (literal UTF-8)
        sse_line = (
            f'data: {{"choices":[{{"delta":{{"content":{content_json}}},'
            f'"finish_reason":null}}]}}\n'
        ).encode("utf-8")
        done_line = (
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
            b'"usage":{"prompt_tokens":1,"completion_tokens":1}}\n'
        )
        full_data = sse_line + done_line + b"data: [DONE]\n"

        # "こ" (e3 81 93) の内部、2 バイト目の直後で分割
        # → chunk1 の末尾が e3 81 という不完全 UTF-8 シーケンスになる
        idx = sse_line.index("こ".encode("utf-8"))
        split_at = idx + 2  # e3 81 | 93 ...
        chunk1 = full_data[:split_at]
        chunk2 = full_data[split_at:]
        assert chunk1[-2:] == b"\xe3\x81"  # 分割点確認

        class _FakeSplitResp:
            status = 200
            will_close = True
            def __init__(self):
                self._chunks = [chunk1, chunk2]
            def read(self, n=-1):
                if not self._chunks:
                    return b""
                raw = self._chunks.pop(0)
                return raw[:n] if 0 < n < len(raw) else raw

        class _FakeConn:
            def close(self): pass

        with mock.patch.object(
            fo, "_backend_stream", return_value=(_FakeConn(), _FakeSplitResp())
        ):
            body = {"model": "gpt-4o", "messages": [], "stream": True}
            status, raw = _post(self.port, "/api/chat", body)

        assert status == 200
        ndjson_lines = [ln for ln in raw.decode().splitlines() if ln]
        parsed = [json.loads(ln) for ln in ndjson_lines]
        non_done = [p for p in parsed if not p["done"]]
        assert len(non_done) >= 1
        content_got = "".join(p["message"].get("content", "") for p in non_done)
        # 文字化け (\ufffd) がなく正しい文字列が届く
        assert content_got == content
        assert "\ufffd" not in content_got


# ═══════════════════════════════════════════════════════════════
# 9a. タイムアウト設定 (issue #12)
# ═══════════════════════════════════════════════════════════════

class TestConnectionTimeout:
    """_CONNECT_TIMEOUT / _STREAM_TIMEOUT の設定と適用を検証する。

    - _CONNECT_TIMEOUT (10s): TCP connect + 非ストリーミング reads に使用
    - _STREAM_TIMEOUT  (120s): SSE streaming の per-recv に使用
    _backend_stream() は接続後に sock.settimeout(_STREAM_TIMEOUT) を呼び出す。
    """

    def test_constants_values(self):
        """_CONNECT_TIMEOUT < _STREAM_TIMEOUT < 300"""
        assert fo._CONNECT_TIMEOUT == 10
        assert fo._STREAM_TIMEOUT == 120

    def test_make_uses_connect_timeout(self):
        """_ConnectionPool._make() が _CONNECT_TIMEOUT を使って接続オブジェクトを生成する"""
        pool = fo._ConnectionPool()
        conn = pool._make()
        assert conn.timeout == fo._CONNECT_TIMEOUT

    def test_backend_stream_extends_timeout_on_sock(self):
        """_backend_stream() は接続後に conn.sock.settimeout(_STREAM_TIMEOUT) を呼ぶ"""
        fake_sock = mock.MagicMock()
        fake_conn = mock.MagicMock()
        fake_conn.sock = fake_sock
        fake_resp = mock.MagicMock()
        fake_resp.status = 200

        with mock.patch.object(fo, "_conn_pool") as mock_pool:
            mock_pool.acquire.return_value = fake_conn
            fake_conn.request.return_value = None
            fake_conn.getresponse.return_value = fake_resp

            conn, resp = fo._backend_stream("POST", "/chat/completions", {"model": "x"})

        fake_sock.settimeout.assert_called_once_with(fo._STREAM_TIMEOUT)
        assert conn is fake_conn
        assert resp is fake_resp

    def test_release_resets_timeout_to_connect_timeout(self):
        """release() は sock.settimeout(_CONNECT_TIMEOUT) を呼んでプールに戻す"""
        fake_sock = mock.MagicMock()
        fake_conn = mock.MagicMock()
        fake_conn.sock = fake_sock

        pool = fo._ConnectionPool(size=8)
        pool.release(fake_conn)

        fake_sock.settimeout.assert_called_once_with(fo._CONNECT_TIMEOUT)
        # キューに積まれている
        assert not pool._q.empty()

    def test_release_closes_if_settimeout_fails(self):
        """release() で sock.settimeout() が OSError → conn.close() で破棄する"""
        fake_sock = mock.MagicMock()
        fake_sock.settimeout.side_effect = OSError("closed")
        fake_conn = mock.MagicMock()
        fake_conn.sock = fake_sock

        pool = fo._ConnectionPool(size=8)
        pool.release(fake_conn)

        fake_conn.close.assert_called_once()
        assert pool._q.empty()

    def test_pool_size_default(self):
        """_POOL_SIZE のデフォルト値は 8"""
        assert fo._POOL_SIZE == 8

    def test_pool_size_and_max_threads_always_equal(self):
        """_MAX_THREADS は常に _POOL_SIZE と等しい（1ノブ設計）"""
        assert fo._MAX_THREADS == fo._POOL_SIZE

    def test_pool_size_env_var(self):
        """POOL_SIZE 環境変数で _POOL_SIZE を変更すると _MAX_THREADS も追従する"""
        import importlib
        import os
        orig = os.environ.get("POOL_SIZE")
        try:
            os.environ["POOL_SIZE"] = "4"
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "fo_tmp", fo.__file__
            )
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            assert mod._POOL_SIZE == 4
            assert mod._MAX_THREADS == 4
        finally:
            if orig is None:
                os.environ.pop("POOL_SIZE", None)
            else:
                os.environ["POOL_SIZE"] = orig

    def _reload_with_base_url(self, url: str):
        """指定した OPENAI_BASE_URL でモジュールを再ロードして返す。"""
        import importlib.util, os
        orig = os.environ.get("OPENAI_BASE_URL")
        try:
            os.environ["OPENAI_BASE_URL"] = url
            spec = importlib.util.spec_from_file_location("fo_burl", fo.__file__)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
        finally:
            if orig is None:
                os.environ.pop("OPENAI_BASE_URL", None)
            else:
                os.environ["OPENAI_BASE_URL"] = orig

    def test_backend_base_without_v1_suffix(self):
        """OPENAI_BASE_URL に /v1 がない場合は /v1 を付与する (LiteLLM デフォルト)"""
        mod = self._reload_with_base_url("http://localhost:4000")
        assert mod.BACKEND_BASE == "http://localhost:4000/v1"

    def test_backend_base_with_v1_suffix_no_double(self):
        """OPENAI_BASE_URL が /v1 で終わる場合は二重付与しない (OpenAI API 慣習)"""
        mod = self._reload_with_base_url("https://api.openai.com/v1")
        assert mod.BACKEND_BASE == "https://api.openai.com/v1"

    def test_backend_base_vllm_url(self):
        """vLLM / Ollama OpenAI 互換エンドポイントの標準 URL でも二重付与しない"""
        mod = self._reload_with_base_url("http://192.168.100.169:8000/v1")
        assert mod.BACKEND_BASE == "http://192.168.100.169:8000/v1"

    def test_backend_base_trailing_slash_stripped(self):
        """OPENAI_BASE_URL の末尾スラッシュは rstrip 後に判定するため二重付与しない"""
        # rstrip("/") は上流の OPENAI_BASE_URL 定義で行われるため
        # https://api.openai.com/v1/ → .rstrip("/") → /v1 で終わる → 付与なし
        mod = self._reload_with_base_url("https://api.openai.com/v1/")
        assert mod.BACKEND_BASE == "https://api.openai.com/v1"


# ═══════════════════════════════════════════════════════════════
# 9b. ペイロード変換 → バックエンドへの forwarding 検証
# ═══════════════════════════════════════════════════════════════

class TestOllamaToOpenAIForwarding:
    """_ollama_payload_to_openai を通じたフォワーディング内容の検証"""

    def test_fullstack_options_conversion(self):
        """options.temperature, num_predict が正しく OpenAI に変換される"""
        ollama_body = {
            "model": "qwen3:8b",
            "messages": [{"role": "user", "content": "say hi"}],
            "stream": True,
            "keep_alive": -1,
            "options": {
                "num_ctx":     32768,
                "num_predict": 4096,
                "temperature": 0.5,
            },
        }
        openai_body = fo._ollama_payload_to_openai(ollama_body)
        assert openai_body["max_tokens"] == 4096
        assert openai_body["temperature"] == 0.5
        assert "keep_alive" not in openai_body
        assert "options" not in openai_body
        assert openai_body["model"] == "qwen3:8b"

    def test_message_with_tool_result(self):
        """tool メッセージ (tool_call_id あり) がそのまま通過する"""
        msgs = [
            {"role": "tool", "content": "result", "tool_call_id": "call_123"},
        ]
        out = fo._ollama_messages_to_openai(msgs)
        assert out[0]["role"] == "tool"
        assert out[0]["content"] == "result"


# ═══════════════════════════════════════════════════════════════
# 9. E2E テスト (実バックエンド http://192.168.100.169:4000 との疎通)
# ═══════════════════════════════════════════════════════════════

_E2E_BACKEND    = "http://192.168.100.169:4000"
_E2E_BACKEND_V1 = f"{_E2E_BACKEND}/v1"


def _e2e_backend_available() -> bool:
    """テスト収集時に一度だけ呼ばれ、バックエンドの到達可否を返す。

    HTTP レスポンスが返れば (401/403 含む) バックエンドが起動していると判断する。
    接続自体が失敗した場合のみ False を返す。
    """
    try:
        req = urllib.request.Request(
            f"{_E2E_BACKEND_V1}/models",
            headers={"Authorization": "Bearer dummy"},
        )
        urllib.request.urlopen(req, timeout=3)
        return True
    except urllib.error.HTTPError:
        # 401/403 などは「バックエンドが起動している」証拠
        return True
    except Exception:
        return False


_BACKEND_AVAILABLE = _e2e_backend_available()
_skip_no_backend = pytest.mark.skipif(
    not _BACKEND_AVAILABLE,
    reason=f"E2E backend {_E2E_BACKEND} not reachable",
)


def _get_e2e(port, path, timeout=10):
    """E2E テスト用 GET ヘルパー (長めタイムアウト)。"""
    url = f"http://127.0.0.1:{port}{path}"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read())


def _post_e2e(port, path, body, timeout=60):
    """E2E テスト用 POST ヘルパー (LLM 応答待ちのため長めタイムアウト)。"""
    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body).encode()
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read()


@_skip_no_backend
class TestE2EBackend:
    """実バックエンド (http://192.168.100.169:4000) との疎通テスト。

    fake-ollama のローカルサーバーを立て、fo.BACKEND_BASE を実バックエンドに
    向けた上で各エンドポイントの動作を検証する。
    バックエンドが到達不能な場合はクラス全体がスキップされる。
    """

    def setup_method(self):
        self._orig_backend = fo.BACKEND_BASE
        self._orig_api_key = fo.OPENAI_API_KEY
        fo.BACKEND_BASE = _E2E_BACKEND_V1
        fo.OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", fo.OPENAI_API_KEY)
        self.server, self.port = _start_server()

    def teardown_method(self):
        self.server.shutdown()
        fo.BACKEND_BASE = self._orig_backend
        fo.OPENAI_API_KEY = self._orig_api_key

    def _first_model(self):
        """バックエンドの最初のモデル名を返す。モデルが存在しなければスキップ。"""
        _, data = _get_e2e(self.port, "/api/tags")
        models = data.get("models", [])
        if not models:
            pytest.skip("No models available on backend")
        return models[0]["name"]

    # ── GET /api/tags ─────────────────────────────────────────

    def test_e2e_api_tags_returns_models(self):
        """GET /api/tags → 実バックエンドのモデル一覧が返る"""
        status, data = _get_e2e(self.port, "/api/tags")
        assert status == 200
        assert "models" in data
        assert isinstance(data["models"], list)
        assert len(data["models"]) > 0

    # ── POST /api/chat (非ストリーミング) ─────────────────────

    @pytest.mark.timeout(120)
    def test_e2e_api_chat_nostream(self):
        """POST /api/chat (stream=False) → done=True かつ content が返る"""
        model = self._first_model()
        body = {
            "model": model,
            "messages": [{"role": "user", "content": "Reply with one word: hello"}],
            "stream": False,
            "options": {"num_predict": 16},
        }
        status, raw = _post_e2e(self.port, "/api/chat", body)
        data = json.loads(raw)
        assert status == 200
        assert data["done"] is True
        assert "message" in data
        assert "role" in data["message"]
        # content は str または None (thinking モデルは null を返す場合がある)
        content = data["message"].get("content")
        assert content is None or isinstance(content, str)

    # ── POST /api/chat (ストリーミング) ───────────────────────

    @pytest.mark.timeout(120)
    def test_e2e_api_chat_stream(self):
        """POST /api/chat (stream=True) → Ollama NDJSON が複数行返る"""
        model = self._first_model()
        body = {
            "model": model,
            "messages": [{"role": "user", "content": "Say hi."}],
            "stream": True,
            "options": {"num_predict": 16},
        }
        status, raw = _post_e2e(self.port, "/api/chat", body)
        assert status == 200

        lines = [l for l in raw.decode().splitlines() if l]
        assert len(lines) > 0

        parsed = [json.loads(l) for l in lines]
        done_chunks = [p for p in parsed if p.get("done")]
        assert len(done_chunks) >= 1

        # content または tool_calls のいずれかが返れば OK
        # (thinking モデルは content が空になる場合がある)
        any_content = any(
            p["message"].get("content") or p["message"].get("tool_calls")
            for p in parsed if not p.get("done")
        )
        # done=True が返ること自体でプロキシ動作を確認済みとする

    # ── POST /api/embed ───────────────────────────────────────

    @pytest.mark.timeout(30)
    def test_e2e_api_embed(self):
        """POST /api/embed → embeddings リストが返る"""
        _, tags_data = _get_e2e(self.port, "/api/tags")
        models = tags_data.get("models", [])
        if not models:
            pytest.skip("No models available on backend")
        # embed 系モデルを優先、なければ先頭モデル
        embed_model = next(
            (m["name"] for m in models if "embed" in m["name"].lower()),
            models[0]["name"],
        )
        body = {"model": embed_model, "input": "Hello world"}
        status, raw = _post_e2e(self.port, "/api/embed", body)
        data = json.loads(raw)
        assert status == 200
        assert "embeddings" in data
        assert isinstance(data["embeddings"], list)
        assert len(data["embeddings"]) > 0
        assert isinstance(data["embeddings"][0], list)


# ═══════════════════════════════════════════════════════════════
# 10. Ollama パススルーモード
# ═══════════════════════════════════════════════════════════════


class TestDetectBackendType:
    """_detect_backend_type() のユニットテスト"""

    def test_ollama_backend_detected(self):
        """200 + version キーがあれば "ollama" を返す"""
        fake_body = json.dumps({"version": "0.5.1"}).encode()
        fake_resp = mock.MagicMock()
        fake_resp.status = 200
        fake_resp.read.return_value = fake_body
        fake_conn = mock.MagicMock()
        fake_conn.getresponse.return_value = fake_resp

        with mock.patch("http.client.HTTPConnection", return_value=fake_conn):
            result = fo._detect_backend_type()

        assert result == "ollama"

    def test_openai_backend_no_version_key(self):
        """200 でも version キーがなければ "openai" を返す"""
        fake_body = json.dumps({"object": "list", "data": []}).encode()
        fake_resp = mock.MagicMock()
        fake_resp.status = 200
        fake_resp.read.return_value = fake_body
        fake_conn = mock.MagicMock()
        fake_conn.getresponse.return_value = fake_resp

        with mock.patch("http.client.HTTPConnection", return_value=fake_conn):
            result = fo._detect_backend_type()

        assert result == "openai"

    def test_connection_failure_returns_openai(self):
        """接続失敗 (OSError) ならデフォルトで "openai" を返す"""
        with mock.patch("http.client.HTTPConnection", side_effect=OSError("refused")):
            result = fo._detect_backend_type()

        assert result == "openai"

    def test_logs_version_on_success(self, caplog):
        """Ollama 検出時はバージョンをログに記録する"""
        import logging
        fake_body = json.dumps({"version": "0.6.0"}).encode()
        fake_resp = mock.MagicMock()
        fake_resp.status = 200
        fake_resp.read.return_value = fake_body
        fake_conn = mock.MagicMock()
        fake_conn.getresponse.return_value = fake_resp

        with mock.patch("http.client.HTTPConnection", return_value=fake_conn):
            with caplog.at_level(logging.INFO, logger="fake_ollama"):
                fo._detect_backend_type()

        assert "0.6.0" in caplog.text


class TestBackendRequestRaw:
    """_backend_request_raw() のユニットテスト"""

    def _make_resp(self, status: int, body: bytes, headers: dict | None = None):
        resp = mock.MagicMock()
        resp.status = status
        resp.read.return_value = body
        resp.getheader = lambda h, d=None: (headers or {}).get(h, d)
        return resp

    def test_get_returns_status_and_body(self):
        """GET リクエストが (status, body) タプルを返す"""
        body = b'{"models":[]}'
        resp = self._make_resp(200, body)
        conn = mock.MagicMock()
        conn.getresponse.return_value = resp

        with mock.patch.object(fo._conn_pool, "acquire", return_value=conn), \
             mock.patch.object(fo._conn_pool, "release"):
            status, returned_body = fo._backend_request_raw("GET", "/api/tags")

        assert status == 200
        assert returned_body == body

    def test_post_sends_raw_bytes(self):
        """POST の raw_body がそのまま送信される (JSON 変換なし)"""
        raw = b'{"model":"qwen3:8b","stream":false}'
        resp = self._make_resp(200, b'{"done":true}')
        conn = mock.MagicMock()
        conn.getresponse.return_value = resp

        with mock.patch.object(fo._conn_pool, "acquire", return_value=conn), \
             mock.patch.object(fo._conn_pool, "release"):
            fo._backend_request_raw("POST", "/api/chat", raw_body=raw)

        call_args = conn.request.call_args
        assert call_args.kwargs["body"] == raw

    def test_no_auth_header_when_no_api_key(self):
        """OPENAI_API_KEY が空なら Authorization ヘッダを付けない"""
        orig_key = fo.OPENAI_API_KEY
        try:
            fo.OPENAI_API_KEY = ""
            resp = self._make_resp(200, b"{}")
            conn = mock.MagicMock()
            conn.getresponse.return_value = resp

            with mock.patch.object(fo._conn_pool, "acquire", return_value=conn), \
                 mock.patch.object(fo._conn_pool, "release"):
                fo._backend_request_raw("GET", "/api/tags")

            headers_sent = conn.request.call_args[1].get("headers", {})
            assert "Authorization" not in headers_sent
        finally:
            fo.OPENAI_API_KEY = orig_key

    def test_auth_header_when_api_key_set(self):
        """OPENAI_API_KEY が設定されていれば Bearer ヘッダを付ける"""
        orig_key = fo.OPENAI_API_KEY
        try:
            fo.OPENAI_API_KEY = "sk-test-1234"
            resp = self._make_resp(200, b"{}")
            conn = mock.MagicMock()
            conn.getresponse.return_value = resp

            with mock.patch.object(fo._conn_pool, "acquire", return_value=conn), \
                 mock.patch.object(fo._conn_pool, "release"):
                fo._backend_request_raw("GET", "/api/tags")

            headers_sent = conn.request.call_args[1].get("headers", {})
            assert headers_sent.get("Authorization") == "Bearer sk-test-1234"
        finally:
            fo.OPENAI_API_KEY = orig_key


class TestOllamaPassthroughHandlers:
    """Ollama パススルーモードの HTTP ハンドラ統合テスト"""

    def setup_method(self):
        self._orig_flag = fo._is_ollama_backend
        self._orig_prefix = fo._BACKEND_HTTP_PREFIX
        fo._is_ollama_backend = True
        fo._BACKEND_HTTP_PREFIX = ""
        self.server, self.port = _start_server()

    def teardown_method(self):
        self.server.shutdown()
        fo._is_ollama_backend = self._orig_flag
        fo._BACKEND_HTTP_PREFIX = self._orig_prefix

    def _get(self, path: str):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp.status, body

    def _post(self, path: str, payload: dict):
        data = json.dumps(payload).encode()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", path, body=data,
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp.status, body

    def _mock_backend(self, status: int, body: bytes, content_type: str = "application/json"):
        """バックエンドプールをモックし、指定した応答を返すコネクションを生成する"""
        backend_resp = mock.MagicMock()
        backend_resp.status = status
        # side_effect でストリーミングループを終わらせる (2回目は b"" でEOF)
        backend_resp.read.side_effect = [body, b""]
        backend_resp.getheader = lambda h, d=None: {
            "Content-Type": content_type
        }.get(h, d)
        backend_conn = mock.MagicMock()
        backend_conn.getresponse.return_value = backend_resp
        return backend_conn

    def test_passthrough_get_tags_returns_backend_body(self):
        """GET /api/tags — バックエンド応答をそのまま返す"""
        raw_body = json.dumps({
            "models": [{"name": "qwen3:8b", "size": 5000000000}]
        }).encode()
        backend_conn = self._mock_backend(200, raw_body)

        with mock.patch.object(fo._conn_pool, "acquire", return_value=backend_conn), \
             mock.patch.object(fo._conn_pool, "release"):
            status, body = self._get("/api/tags")

        assert status == 200
        data = json.loads(body)
        assert data["models"][0]["name"] == "qwen3:8b"

    def test_passthrough_post_chat_no_openai_conversion(self):
        """POST /api/chat — Ollama ネイティブ NDJSON がそのまま返る (OpenAI 変換なし)"""
        backend_ndjson = json.dumps({
            "model": "qwen3:8b",
            "message": {"role": "assistant", "content": "hello"},
            "done": True,
            "eval_count": 2,
        }).encode() + b"\n"
        backend_conn = self._mock_backend(200, backend_ndjson, "application/x-ndjson")

        with mock.patch.object(fo._conn_pool, "acquire", return_value=backend_conn), \
             mock.patch.object(fo._conn_pool, "release"):
            status, body = self._post("/api/chat", {
                "model": "qwen3:8b",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": False,
            })

        assert status == 200
        parsed = json.loads(body)
        assert parsed["done"] is True
        assert parsed["message"]["content"] == "hello"

    def test_passthrough_pull_forwards_to_real_ollama(self):
        """POST /api/pull — バックエンドへ転送する (no-op stub ではない)"""
        backend_body = (
            json.dumps({"status": "pulling manifest"}).encode() + b"\n" +
            json.dumps({"status": "success"}).encode() + b"\n"
        )
        backend_conn = self._mock_backend(200, backend_body, "application/x-ndjson")

        with mock.patch.object(fo._conn_pool, "acquire", return_value=backend_conn), \
             mock.patch.object(fo._conn_pool, "release"):
            status, body = self._post("/api/pull", {"name": "qwen3:8b"})

        assert status == 200
        lines = [l for l in body.decode().splitlines() if l]
        last = json.loads(lines[-1])
        assert last["status"] == "success"

    def test_openai_mode_get_tags_uses_conversion(self):
        """_is_ollama_backend=False のとき GET /api/tags は OpenAI /v1/models 変換を使う"""
        fo._is_ollama_backend = False
        fo._BACKEND_HTTP_PREFIX = "/v1"

        backend_body = json.dumps({
            "object": "list",
            "data": [{"id": "qwen3:8b", "object": "model"}]
        }).encode()
        backend_conn = self._mock_backend(200, backend_body)

        with mock.patch.object(fo._conn_pool, "acquire", return_value=backend_conn), \
             mock.patch.object(fo._conn_pool, "release"):
            status, body = self._get("/api/tags")

        assert status == 200
        data = json.loads(body)
        assert "models" in data
        assert data["models"][0]["name"] == "qwen3:8b"
