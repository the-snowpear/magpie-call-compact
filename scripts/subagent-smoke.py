"""Real Claude child engine, ordinary Magpie address, isolated providers only."""
import importlib.util
import json
import re
from pathlib import Path
import sys

from client_fixture import Fixture, frame

spec = importlib.util.spec_from_file_location("client_smoke", Path(__file__).with_name("client-smoke.py"))
common = importlib.util.module_from_spec(spec)
spec.loader.exec_module(common)


class ChildFixture(Fixture):
    def __init__(self, client, mode):
        super().__init__(client, mode)
        self.client_tools = "Agent,Read"
        self.parent_requests = 0
        self.child_requests = 0
        self.child_compacts = 0
        self.child_continued = False
        self.previous_child = False

    def is_child(self, body):
        if self.client == "codex":
            for item in body.get("input", []):
                if item.get("role") != "user":
                    continue
                content = item.get("content", "")
                text = content if isinstance(content, str) else "\n".join(part.get("text", "") for part in content)
                if "CHILD_ONLY" in text:
                    return True
            return False
        system = body.get("system", body.get("instructions", []))
        texts = system if isinstance(system, str) else "\n".join(part.get("text", "") for part in system)
        return "cc_is_subagent=true" in texts or "You are already the dedicated agent for this task." in texts

    def claude_reply(self, handler, body, compact):
        child = self.is_child(body) or (compact and self.previous_child)
        self.requests[-1]["child"] = child
        if compact:
            if child:
                self.child_compacts += 1
            return super().claude_reply(handler, body, compact)
        self.previous_child = child
        if child:
            self.child_requests += 1
            self.child_continued |= self.child_compacts > 0
            tool = self.child_requests <= (5 if self.mode == "subagent-strict-cap" else 4)
            content = {"type": "tool_use", "id": f"toolu_child_{len(self.requests)}", "name": "Read", "input": {"file_path": str(self.folder / "work" / "fixture.txt")}} if tool else {"type": "text", "text": "CHILD_DONE"}
        else:
            self.parent_requests += 1
            tool = self.parent_requests == 1
            name = next((x["name"] for x in body.get("tools", []) if x["name"] in ("Agent", "Task")), "Agent")
            content = {"type": "tool_use", "id": "toolu_spawn_child", "name": name, "input": {"description": "Offline child fixture", "prompt": "Read fixture.txt twice then say CHILD_DONE.", "subagent_type": "general-purpose", "run_in_background": False}} if tool else {"type": "text", "text": "PROBE_DONE"}
        usage = {"input_tokens": 1000, "output_tokens": 10, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        message = {"id": f"msg_child_{len(self.requests)}", "type": "message", "role": "assistant", "content": [content], "model": body["model"], "stop_reason": "tool_use" if tool else "end_turn", "stop_sequence": None, "usage": usage}
        block = {**content, "input": {}} if tool else {"type": "text", "text": ""}
        delta = {"type": "input_json_delta", "partial_json": json.dumps(content["input"])} if tool else {"type": "text_delta", "text": content["text"]}
        events = [
            {"type": "message_start", "message": {**message, "content": [], "stop_reason": None}},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": message["stop_reason"]}, "usage": usage},
            {"type": "message_stop"},
        ]
        handler.send(200, b"".join(frame(event) for event in events), True)

    def codex_reply(self, handler, body, compact):
        child = self.is_child(body)
        self.requests[-1]["child"] = child
        seq = len(self.requests)
        if compact:
            if child:
                self.child_compacts += 1
            text = "CHILD_ONLY: read fixture.txt twice then finish CHILD_DONE." if child else "Main fixture: child was spawned. Wait for it, then finish PROBE_DONE."
            if self.client.startswith("claude"):
                text = "<summary>" + text + "</summary>"
            item = {"type": "message", "id": f"summary_{seq}", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": text, "annotations": []}]}
        elif child:
            self.child_requests += 1
            self.child_continued |= self.child_compacts > 0
            if self.child_requests <= (5 if self.mode == "subagent-strict-cap" else 4):
                name = "exec_command" if self.client == "codex" else "Read"
                args = {"cmd": "echo child_fixture", "workdir": str(self.folder / "work")} if self.client == "codex" else {"file_path": str(self.folder / "work" / "fixture.txt")}
                item = {"type": "function_call", "id": f"fc_child_{seq}", "call_id": f"call_child_{seq}", "name": name, "arguments": json.dumps(args), "status": "completed"}
            else:
                item = {"type": "message", "id": f"msg_{seq}", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "CHILD_DONE", "annotations": []}]}
        else:
            self.parent_requests += 1
            if self.parent_requests == 1:
                name = next(tool["name"] for tool in body["tools"] if "spawn_agent" in tool.get("name", "")) if self.client == "codex" else "Agent"
                args = {"message": "CHILD_ONLY: execute echo child_fixture twice, then say CHILD_DONE.", "fork_context": False} if self.client == "codex" else {"description": "Offline child fixture", "prompt": "Read fixture.txt twice then say CHILD_DONE.", "subagent_type": "general-purpose", "run_in_background": False}
                item = {"type": "function_call", "id": f"fc_spawn_{seq}", "call_id": f"call_spawn_{seq}", "name": name, "arguments": json.dumps(args), "status": "completed"}
            elif self.parent_requests == 2 and self.client == "codex":
                serialized = json.dumps(body)
                found = re.search(r'agent_id\\?"\s*:\s*\\?"([^"\\]+)', serialized)
                if not found:
                    raise AssertionError("The native spawn must return an agent ID")
                name = next(tool["name"] for tool in body["tools"] if "wait_agent" in tool.get("name", ""))
                item = {"type": "function_call", "id": f"fc_wait_{seq}", "call_id": f"call_wait_{seq}", "name": name, "arguments": json.dumps({"targets": [found[1]], "timeout_ms": 10000}), "status": "completed"}
            else:
                item = {"type": "message", "id": f"msg_{seq}", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "PROBE_DONE", "annotations": []}]}
        response = {"id": f"resp_fixture_{seq}", "object": "response", "status": "completed", "created_at": 1795795200, "model": body["model"], "output": [item], "usage": {"input_tokens": 1000, "output_tokens": 10, "total_tokens": 1010}}
        events = [{"type": "response.created", "response": {**response, "status": "in_progress", "output": [], "usage": None}}, {"type": "response.output_item.added", "output_index": 0, "item": item}]
        if item["type"] == "message":
            events.append({"type": "response.output_text.delta", "item_id": item["id"], "output_index": 0, "content_index": 0, "delta": item["content"][0]["text"]})
        events += [{"type": "response.output_item.done", "output_index": 0, "item": item}, {"type": "response.completed", "response": response}]
        handler.send(200, b"".join(frame(event) for event in events), True)


common.Fixture = ChildFixture
reports = []
for pair in sys.argv[1:] or ["claude-desktop:subagent", "claude-desktop:subagent-limit", "claude-desktop:subagent-strict-cap", "codex:subagent", "codex:subagent-limit"]:
    client, mode = pair.split(":")
    reports.append(common.run_client(client, mode))
output = common.PLUGIN / ".test-results" / "subagent-smoke.json"
output.write_text(json.dumps({"reports": reports}, ensure_ascii=False, indent=2), encoding="utf-8")
print("PASS: child compacted and continued; the main counter, cycle and signals remained isolated.")
