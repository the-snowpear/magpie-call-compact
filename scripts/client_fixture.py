"""Isolated native-client compaction probes against a loopback fixture only."""
from __future__ import annotations

import base64
import gzip
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(tempfile.mkdtemp(prefix="native-compaction-probe-"))
PROMPT = "This is an offline protocol fixture. Use the offered plan tool or Bash echo twice, then say PROBE_DONE."


def frame(event: dict) -> bytes:
    return ("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n").encode()


class Fixture:
    def __init__(self, client: str, mode: str):
        self.client = client
        self.mode = mode
        self.ordinary = 0
        self.compacts = 0
        self.requests: list[dict] = []
        self.folder = ROOT / (client + "-" + mode)
        self.folder.mkdir()
        self.finished = threading.Event()
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def send(self, status: int, payload, stream: bool = False):
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)
                self.close_connection = True

            def do_GET(self):
                self.send(200, {"data": [], "has_more": False})

            def do_POST(self):
                data = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if self.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
                body = json.loads(data or b"{}")
                if "count_tokens" in self.path:
                    self.send(200, {"input_tokens": 500})
                    return
                serialized = json.dumps(body).lower()
                is_compact = (
                    self.path.endswith("/compact")
                    or any(x.get("type") == "compaction_trigger" for x in body.get("input", []) if isinstance(x, dict))
                    or "tasked with summarizing conversations" in serialized
                    or "you are performing a context checkpoint compaction." in serialized
                    or (fixture.client.startswith("claude") and "summarize the conversation" in serialized and "summary" in serialized)
                    or (fixture.client.startswith("claude") and "your task is to create a detailed summary of the conversation so far" in serialized)
                )
                if is_compact:
                    fixture.compacts += 1
                    kind = "compact"
                else:
                    fixture.ordinary += 1
                    kind = "ordinary"
                row = {
                    "path": self.path,
                    "kind": kind,
                    "ordinary_index": fixture.ordinary,
                    "compact_index": fixture.compacts,
                    "model": body.get("model"),
                    "stream": body.get("stream"),
                    "input_items": len(body.get("input", body.get("messages", []))),
                    "tools": [x.get("name", x.get("type")) for x in body.get("tools", [])],
                }
                fixture.requests.append(row)
                n = len(fixture.requests)
                (fixture.folder / f"request-{n}.json").write_text(json.dumps(body, indent=2), encoding="utf-8")
                print(json.dumps({"client": fixture.client, "mode": fixture.mode, **row}), flush=True)
                if n > 12:
                    self.send(400, {"error": {"message": "fixture request bound"}})
                    return
                limit_active = fixture.mode in ("turn-limit", "upstream-http", "upstream-sse") and fixture.compacts == 0
                if fixture.mode == "subagent-limit":
                    limit_active = fixture.is_child(body) and fixture.child_compacts == 0
                # The incident provider rejects even summary requests once a child
                # has exhausted the conversation's ordinary-call budget.
                exhausted = (fixture.mode == "subagent-strict-cap" and fixture.child_requests >= 5
                             and not fixture.child_compacts and (is_compact or fixture.is_child(body)))
                if exhausted or (limit_active and not is_compact and fixture.ordinary >= 3):
                    if fixture.mode == "upstream-sse":
                        cap = {"type": "session_turn_limit_exceeded", "code": "session_turn_limit_exceeded", "message": "This conversation has reached 100 model turns."}
                        event = {"type": "response.failed", "response": {"id": "resp_cap", "object": "response", "status": "failed", "error": cap}} if "/responses" in self.path else {"type": "error", "error": cap}
                        self.send(200, frame(event), True)
                        return
                    self.send(400, {"error": {"type": "session_turn_limit_exceeded", "code": "session_turn_limit_exceeded", "message": "当前会话模型已回复 100 轮，达到上限。Codex 请输入 /compact 压缩上下文后继续，或输入 /new 新开会话；其他客户端请新建对话。This conversation has reached 100 model turns. Run /compact to continue with a summarized context, or /new to start a new session."}})
                    return
                if fixture.mode == "overflow" and not is_compact and fixture.ordinary == 3:
                    if fixture.client == "claude":
                        self.send(413, {"type": "error", "error": {"type": "request_too_large", "message": "Prompt is too long (200001 tokens > 200000 tokens)"}})
                    else:
                        event = {"type": "response.failed", "response": {"id": "resp_fixture_error", "object": "response", "status": "failed", "error": {"code": "context_length_exceeded", "message": "Your input exceeds the context window of this model."}}}
                        self.send(200, frame(event), True)
                    return
                if "/responses" in self.path:
                    fixture.codex_reply(self, body, is_compact)
                else:
                    fixture.claude_reply(self, body, is_compact)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def codex_reply(self, handler, body, compact):
        seq = len(self.requests)
        usage = 910000 if self.mode == "usage" and self.ordinary == 2 and not compact else 10000
        tool = not compact and self.ordinary <= 2
        if compact:
            text = "Fixture summary: Two harmless tool calls completed. Continue to PROBE_DONE."
            if self.client.startswith("claude"):
                text = "<summary>" + text + "</summary>"
            item = {"type": "message", "id": f"summary_fixture_{seq}", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": text, "annotations": []}]}
        elif tool:
            offered = [x.get("name") for x in body.get("tools", [])]
            name = "Read" if "Read" in offered else "update_plan" if "update_plan" in offered else "exec_command"
            args = {"file_path": str(self.folder / "work" / "fixture.txt")} if name == "Read" else {"plan": [{"step": "Harmless offline fixture", "status": "in_progress"}]} if name == "update_plan" else {"cmd": "echo probe_tool", "workdir": str(self.folder / "work")}
            item = {"type": "function_call", "id": f"fc_fixture_{seq}", "call_id": f"call_fixture_{seq}", "name": name, "arguments": json.dumps(args), "status": "completed"}
        else:
            item = {"type": "message", "id": f"msg_fixture_{seq}", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "PROBE_DONE", "annotations": []}]}
        response = {"id": f"resp_fixture_{seq}", "object": "response", "created_at": 1795795200, "model": body.get("model"), "status": "completed", "output": [item], "usage": {"input_tokens": usage, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 10, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": usage + 10}}
        if not body.get("stream"):
            handler.send(200, response)
            return
        events = [{"type": "response.created", "response": {**response, "status": "in_progress", "output": [], "usage": None}}, {"type": "response.output_item.added", "output_index": 0, "item": item}]
        if item["type"] == "message":
            events.extend([
                {"type": "response.content_part.added", "item_id": item["id"], "output_index": 0, "content_index": 0, "part": {"type": "output_text", "text": "", "annotations": []}},
                {"type": "response.output_text.delta", "item_id": item["id"], "output_index": 0, "content_index": 0, "delta": item["content"][0]["text"]},
                {"type": "response.output_text.done", "item_id": item["id"], "output_index": 0, "content_index": 0, "text": item["content"][0]["text"]},
            ])
        events.extend([{"type": "response.output_item.done", "output_index": 0, "item": item}, {"type": "response.completed", "response": response}])
        handler.send(200, b"".join(frame(e) for e in events), True)

    def claude_reply(self, handler, body, compact):
        seq = len(self.requests)
        tool = not compact and self.ordinary <= 2
        usage = 195000 if self.mode == "usage" and self.ordinary == 2 and not compact else 1000
        if tool:
            content = {"type": "tool_use", "id": f"toolu_fixture_{seq}", "name": "Read", "input": {"file_path": str(self.folder / "work" / "fixture.txt")}}
        else:
            content = {"type": "text", "text": "<summary>Offline fixture. Two harmless echoes were run. Next reply PROBE_DONE.</summary>" if compact else "PROBE_DONE"}
        message = {"id": f"msg_fixture_{seq}", "type": "message", "role": "assistant", "content": [content], "model": body.get("model"), "stop_reason": "tool_use" if tool else "end_turn", "stop_sequence": None, "usage": {"input_tokens": usage, "output_tokens": 10, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}
        if not body.get("stream"):
            handler.send(200, message)
            return
        start = {**message, "content": [], "stop_reason": None, "usage": {**message["usage"], "output_tokens": 0}}
        block = {**content, "input": {}} if tool else {"type": "text", "text": ""}
        delta = {"type": "input_json_delta", "partial_json": json.dumps(content["input"])} if tool else {"type": "text_delta", "text": content["text"]}
        events = [
            {"type": "message_start", "message": start},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None}, "usage": message["usage"]},
            {"type": "message_stop"},
        ]
        handler.send(200, b"".join(frame(e) for e in events), True)

    def run(self):
        port = getattr(self, "gateway_port", self.server.server_address[1])
        base = getattr(self, "gateway_base_url", f"http://127.0.0.1:{port}")
        cfg = self.folder / "home"
        cfg.mkdir()
        work = self.folder / "work"
        work.mkdir()
        (work / "fixture.txt").write_text("Harmless offline compaction fixture.\n", encoding="utf-8")
        env = os.environ.copy()
        for key in list(env):
            if key.startswith(("ANTHROPIC_", "CLAUDE_", "OPENAI_", "CODEX_")) or key.upper() in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}:
                env.pop(key, None)
        env.update({"NO_PROXY": "*", "no_proxy": "*"})
        if self.client == "codex":
            config = f'''model = "xingchiapi/probe"
model_provider = "fixture"
model_context_window = 1000000
model_auto_compact_token_limit = 900000
approval_policy = "never"
[model_providers.fixture]
name = "fixture"
base_url = "{base}/v1"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
http_headers = {{ "Authorization" = "Bearer magpie-codex" }}
request_max_retries = 0
stream_max_retries = 0
[model_providers.fixture.capabilities]
remote_compaction = "v2"
'''
            (cfg / "config.toml").write_text(config, encoding="utf-8")
            env["CODEX_HOME"] = str(cfg)
            command = [shutil.which("codex"), "exec", "--skip-git-repo-check", "--json", "--sandbox", "danger-full-access", "--color", "never", "-C", str(work), PROMPT]
        else:
            env.update({
                "CLAUDE_CONFIG_DIR": str(cfg), "ANTHROPIC_BASE_URL": base,
                "ANTHROPIC_API_KEY": "fixture-dummy", "ANTHROPIC_AUTH_TOKEN": "fixture-dummy",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
                "CLAUDE_CODE_USE_BEDROCK": "0", "CLAUDE_CODE_USE_VERTEX": "0", "CLAUDE_CODE_USE_FOUNDRY": "0",
            })
            env.pop("CLAUDECODE", None)
            if self.client == "claude-desktop":
                env["ANTHROPIC_CUSTOM_HEADERS"] = "User-Agent: claude-cli/2.1.330 (external, claude-desktop-3p, agent-sdk/0.3.330)"
                env["ANTHROPIC_API_KEY"] = "magpie-claude-desktop"
                env["ANTHROPIC_AUTH_TOKEN"] = "magpie-claude-desktop"
            tools = getattr(self, "client_tools", "Read")
            command = [os.environ.get("CALL_COMPACT_CLAUDE_BINARY") or shutil.which("claude"), "-p", PROMPT, "--model", getattr(self, "client_model", "xingchiapi/probe"), "--max-turns", "8", "--output-format", "json", "--tools", tools, "--allowedTools", tools, "--setting-sources", ""]
            if self.client == "claude-desktop" and self.mode not in ("plugin", "subagent-strict-cap"):
                # Match the per-model window Magpie wrote for the observed
                # Desktop setup. Unknown [1m] models without an explicit
                # window use reactive overflow recovery in Claude 2.1.330.
                model_key = getattr(self, "client_model", "xingchiapi/probe").removesuffix("[1m]")
                command.extend(["--settings", json.dumps({"modelSettings": {model_key: {"autoCompactWindow": 500000}}})])
        try:
            if getattr(self, "app_client", ""):
                from app_server_client import run_app_server
                result = run_app_server(command[0], env, work, self.app_client, PROMPT, timeout=50)
            else:
                result = subprocess.run(command, cwd=work, env=env, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace", timeout=50)
            exit_code = result.returncode
            stdout, stderr = result.stdout, result.stderr
        except subprocess.TimeoutExpired as error:
            exit_code = "timeout"
            stdout, stderr = error.stdout or b"", error.stderr or b""
            stdout = stdout.decode("utf-8", "replace") if isinstance(stdout, bytes) else stdout
            stderr = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else stderr
        finally:
            self.server.shutdown()
            self.server.server_close()
        (self.folder / "stdout.txt").write_text(stdout, encoding="utf-8")
        (self.folder / "stderr.txt").write_text(stderr, encoding="utf-8")
        report = {"client": self.client, "mode": self.mode, "exit": exit_code, "ordinary": self.ordinary, "compacts": self.compacts, "sequence": self.requests, "stdout_tail": stdout[-3000:], "stderr_tail": stderr[-1200:], "folder": str(self.folder)}
        (self.folder / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print("RESULT " + json.dumps(report, ensure_ascii=False), flush=True)
        return report


if __name__ == "__main__":
    print("PROBE_ROOT " + str(ROOT), flush=True)
    selected = sys.argv[1:] or ["codex:usage", "codex:overflow", "claude:usage", "claude:overflow"]
    reports = []
    for pair in selected:
        client, mode = pair.split(":")
        reports.append(Fixture(client, mode).run())
    (ROOT / "reports.json").write_text(json.dumps(reports, indent=2), encoding="utf-8")
