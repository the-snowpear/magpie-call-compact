"""Explicit client compaction, separate from the token-triggered path.

Codex uses the public App Server thread/compact/start RPC. Claude uses the
client's /compact command in a resumed print session. The Desktop-shaped
case runs the same Claude CLI engine with its observed Desktop SDK UA.
Everything goes through actual Magpie into the local fixture.
"""
from __future__ import annotations

import json
import importlib.util
import queue
from pathlib import Path
import subprocess
import sys
import threading
import time

module_spec = importlib.util.spec_from_file_location("client_smoke", Path(__file__).with_name("client-smoke.py"))
client_smoke = importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(client_smoke)
run_client, PLUGIN, ROOT = client_smoke.run_client, client_smoke.PLUGIN, client_smoke.ROOT

sys.stdout.reconfigure(encoding="utf-8")
original_run = subprocess.run
checkpoints = []


def snapshot(work, phase):
    time.sleep(0.25)
    paths = [path for path in (Path(work).parent / "plugin-state").glob("*.json") if len(path.stem) == 64]
    assert len(paths) == 1, paths
    state = json.loads(paths[0].read_text(encoding="utf-8"))
    checkpoints.append({"phase": phase, "state": state})
    return state


def codex_app_server(command, kwargs):
    work = kwargs["cwd"]
    process = subprocess.Popen([command[0], "app-server"], cwd=work, env=kwargs["env"],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, encoding="utf-8", errors="replace")
    inbox = queue.Queue()
    trace, errors = [], []

    def collect():
        for line in process.stdout:
            try:
                inbox.put(json.loads(line))
            except json.JSONDecodeError:
                pass

    threading.Thread(target=collect, daemon=True).start()
    threading.Thread(target=lambda: errors.extend(process.stderr.readlines()), daemon=True).start()
    sequence = 0

    def send(value):
        process.stdin.write(json.dumps(value) + "\n")
        process.stdin.flush()

    def wait(predicate):
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            message = inbox.get(timeout=max(.1, deadline - time.monotonic()))
            trace.append(message)
            if predicate(message):
                return message
        raise TimeoutError("app-server notification: " + json.dumps(trace[-8:]))

    def call(method, params):
        nonlocal sequence
        sequence += 1
        identifier = sequence
        send({"id": identifier, "method": method, "params": params})
        response = wait(lambda value: value.get("id") == identifier)
        if "error" in response:
            raise RuntimeError(response["error"])
        return response["result"]

    try:
        call("initialize", {"clientInfo": {"name": "codex_cli_rs", "version": "0.2.0"}, "capabilities": {"experimentalApi": True}})
        send({"method": "initialized"})
        thread = call("thread/start", {"cwd": str(work), "model": "xingchiapi/probe", "modelProvider": "fixture", "approvalPolicy": "never", "sandbox": "danger-full-access"})
        thread_id = thread["thread"]["id"]

        def turn(text):
            call("turn/start", {"threadId": thread_id, "input": [{"type": "text", "text": text}]})
            end = wait(lambda value: value.get("method") == "turn/completed" and value.get("params", {}).get("threadId") == thread_id)
            assert end["params"]["turn"]["status"] == "completed", end

        turn(command[-1])
        before = snapshot(work, "before-manual")
        assert before["count"] == 3, before
        call("thread/compact/start", {"threadId": thread_id})
        wait(lambda value: value.get("method") == "thread/compacted" or value.get("method") == "item/completed" and value.get("params", {}).get("item", {}).get("type") == "contextCompaction")
        after = snapshot(work, "after-manual")
        # Magpie handles a non-native Codex compaction_trigger before its
        # agent hooks. Confirmation is observable on the following request.
        assert after["count"] in (0, 3), after
        turn("Continue after the manual compact; say PROBE_DONE.")
        resumed = snapshot(work, "after-next-request")
        assert resumed["count"] == 1 and resumed["cycle"] == 1, resumed
        turn("One more ordinary request before another manual compact; say PROBE_DONE.")
        before = snapshot(work, "before-second-manual")
        assert before["count"] == 2, before
        call("thread/compact/start", {"threadId": thread_id})
        wait(lambda value: value.get("method") == "thread/compacted" or value.get("method") == "item/completed" and value.get("params", {}).get("item", {}).get("type") == "contextCompaction")
        snapshot(work, "after-second-manual")
        turn("Continue after the second manual compact; say PROBE_DONE.")
        resumed = snapshot(work, "after-second-next-request")
        assert resumed["count"] == 1 and resumed["cycle"] == 2, resumed
        return subprocess.CompletedProcess(command, 0, "PROBE_DONE\n" + json.dumps(trace), "".join(errors))
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            original_run(["taskkill", "/pid", str(process.pid), "/t", "/f"], capture_output=True, timeout=10)
        (Path(work).parent / "app-server-trace.json").write_text(json.dumps(trace, indent=2), encoding="utf-8")


def intercepted(command, **kwargs):
    program = str(command[0]).lower()
    if "claude" in Path(program).name and "-p" in command:
        first = original_run(command, **kwargs)
        assert first.returncode == 0, first.stderr
        before = snapshot(kwargs["cwd"], "before-manual")
        assert before["count"] == 3, before
        result = json.loads(first.stdout.splitlines()[-1])
        compact_command = list(command)
        compact_command[compact_command.index("-p") + 1] = "/compact"
        compact_command.extend(["--resume", result["session_id"]])
        compact = original_run(compact_command, **kwargs)
        assert compact.returncode == 0, compact.stdout + compact.stderr
        after = snapshot(kwargs["cwd"], "after-manual")
        assert after["count"] == 0 and after.get("pendingSummary"), after
        resumed = original_run([*command, "--resume", result["session_id"]], **kwargs)
        assert resumed.returncode == 0, resumed.stdout + resumed.stderr
        state = snapshot(kwargs["cwd"], "after-next-request")
        assert state["count"] == 1 and state["cycle"] == 1, state
        extra = original_run([*command, "--resume", result["session_id"]], **kwargs)
        assert extra.returncode == 0, extra.stdout + extra.stderr
        before = snapshot(kwargs["cwd"], "before-second-manual")
        assert before["count"] == 2, before
        compact_again = original_run(compact_command, **kwargs)
        assert compact_again.returncode == 0, compact_again.stdout + compact_again.stderr
        after = snapshot(kwargs["cwd"], "after-second-manual")
        assert after["count"] == 0 and after.get("pendingSummary"), after
        final = original_run([*command, "--resume", result["session_id"]], **kwargs)
        assert final.returncode == 0, final.stdout + final.stderr
        state = snapshot(kwargs["cwd"], "after-second-next-request")
        assert state["count"] == 1 and state["cycle"] == 2, state
        parts = [first, compact, resumed, extra, compact_again, final]
        return subprocess.CompletedProcess(command, 0, "".join(p.stdout for p in parts), "".join(p.stderr for p in parts))
    if "codex" in Path(program).name and "exec" in command:
        return codex_app_server(command, kwargs)
    return original_run(command, **kwargs)


if __name__ == "__main__":
    subprocess.run = intercepted
    clients = sys.argv[1:] or ["codex", "claude", "claude-desktop"]
    reports = []
    try:
        for client in clients:
            start = len(checkpoints)
            report = run_client(client, "manual")
            report["manualCheckpoints"] = checkpoints[start:]
            reports.append(report)
    finally:
        subprocess.run = original_run
        output = PLUGIN / ".test-results" / "manual-smoke.json"
        output.parent.mkdir(exist_ok=True)
        output.write_text(json.dumps({"root": str(ROOT), "reports": reports, "checkpoints": checkpoints}, ensure_ascii=False, indent=2), encoding="utf-8")
    print("PASS: two manual compactions reset each client's next request to 1, without a double reset. Claude also reports 0 after each summary reply.")
