"""Native tool-loop -> real Magpie plugin -> loopback model fixture integration.

Requires Magpie, Bun, Codex and Claude Code on PATH. No provider credentials or
real upstream model are used. All configuration belongs to a temporary folder.
Use codex@orca_desktop:upstream-http or codex@t3_code:upstream-sse to exercise
the native app-server transport with a third-party client name.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
import urllib.request

from client_fixture import Fixture, ROOT

sys.stdout.reconfigure(encoding="utf-8")
PLUGIN = Path(__file__).resolve().parents[1]
MAGPIE = shutil.which("magpie")
BUN = os.environ.get("MAGPIE_BUN") or shutil.which("bun")
if not MAGPIE or not BUN:
    raise RuntimeError("Magpie and Bun must be on PATH")


def run_client(client, mode="plugin"):
    client, _, app_client = client.partition("@")
    fixture = Fixture(client, mode)
    if app_client:
        target = fixture.folder.with_name(app_client + "-" + mode)
        fixture.folder.rename(target)
        fixture.folder = target
        fixture.app_client = app_client
    folder = fixture.folder
    config = folder / "magpie-config" / "magpie"
    config.mkdir(parents=True)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        page_port = probe.getsockname()[1]
    fixture.gateway_port = port
    upstream = fixture.server.server_address[1]
    state_dir = folder / "plugin-state"
    upstream_only = mode in ("upstream-http", "upstream-sse", "upstream-retry")
    if mode == "upstream-retry":
        ordinary_reply = fixture.codex_reply

        def reply_after_background_recovery(handler, body, compact):
            if not compact and fixture.ordinary == 2:
                # Recreate the incident's persisted state before the foreground
                # needs recovery. A background call already consumed one signal.
                for path in state_dir.glob("*.json"):
                    if len(path.stem) != 64:
                        continue
                    row = json.loads(path.read_text(encoding="utf-8"))
                    row.update(turnLimitPending=True, cycleRecoveries=1)
                    at = row["lastRequestAt"]
                    row["events"].extend([{"type": "turn-limit", "at": at}, {"type": "recovery-signal", "at": at}])
                    path.write_text(json.dumps(row), encoding="utf-8")
            return ordinary_reply(handler, body, compact)

        fixture.codex_reply = reply_after_background_recovery
    interval = 4 if mode in ("subagent", "subagent-strict-cap") else 2 if mode == "plugin" or upstream_only else 95
    env = {
        **os.environ,
        "USERPROFILE": str(folder), "LOCALAPPDATA": str(folder / "local"),
        "APPDATA": str(folder / "roaming"), "XDG_CONFIG_HOME": str(config.parent),
        "XDG_CACHE_HOME": str(folder / "magpie-cache"), "MAGPIE_NO_ACCOUNTS": "1",
        "MAGPIE_BUN": BUN, "MAGPIE_ADDR": f"127.0.0.1:{port}",
    }
    provider_command = [
        MAGPIE, "provider", "add", "Fixture", "id=xingchiapi",
        f"responses=http://127.0.0.1:{upstream}/v1",
        "models=probe", "key=fixture-dummy",
    ]
    if os.environ.get("CALL_COMPACT_RESPONSES_ONLY") != "1":
        provider_command.append(f"anthropic=http://127.0.0.1:{upstream}")
    subprocess.run(provider_command, env=env, capture_output=True, check=True, timeout=30)
    (config / "plugins.json").write_text(json.dumps({"plugins": [{
        "spec": str(PLUGIN), "options": {"providers": ["xingchiapi"], "interval": interval, "triggerOnInterval": not upstream_only, "triggerTokens": int(os.environ.get("CALL_COMPACT_TEST_TRIGGER_TOKENS", "1000000")), "stateDir": str(state_dir), "pagePort": page_port},
    }]}), encoding="utf-8")
    log = open(folder / "magpie.log", "w", encoding="utf-8")
    gateway = subprocess.Popen([MAGPIE, "serve"], env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if gateway.poll() is not None:
                raise RuntimeError("Magpie exited; see " + str(folder / "magpie.log"))
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=0.5).close()
                break
            except OSError:
                time.sleep(0.15)
        else:
            raise TimeoutError("Magpie startup timed out")
        if client == "claude-desktop":
            request = urllib.request.Request(f"http://127.0.0.1:{port}/v1/models", headers={"Authorization": "Bearer magpie-claude-desktop"})
            with urllib.request.urlopen(request, timeout=5) as response:
                catalog = json.load(response)
            fixture.client_model = next(row["id"] for row in catalog["data"] if row.get("owned_by") == "xingchiapi") + "[1m]"
            # The fixture's probe has no catalog reasoning metadata. Use the
            # equivalent effort alias, as the user's real Desktop sends it.
            fixture.client_model = fixture.client_model.replace("anthropic/magpie-", "mythos-magpie-")
            assert fixture.client_model != "xingchiapi/probe[1m]", "Desktop test requires a real Magpie alias"
        report = fixture.run()
        sequence = [request["kind"] for request in report["sequence"]]
        assert report["exit"] == 0, report
        if mode.startswith("subagent"):
            assert report["compacts"] >= 1 and fixture.child_requests >= 2, report
            assert fixture.child_compacts >= 1 and fixture.child_continued, report
        elif mode == "turn-limit" or upstream_only:
            assert sequence[0:2] == ["ordinary", "ordinary"] and sequence[-2:] == ["compact", "ordinary"], sequence
            assert sequence.count("compact") == 1, sequence
        else:
            expected = ["ordinary", "ordinary", "ordinary", "compact", "ordinary", "ordinary", "compact", "ordinary"] if mode == "manual" else ["ordinary", "ordinary", "compact", "ordinary"]
            assert sequence == expected, sequence
        time.sleep(0.15)
        states = [json.loads(file.read_text(encoding="utf-8")) for file in state_dir.glob("*.json") if len(file.stem) == 64]
        assert len(states) == (2 if mode.startswith("subagent") else 1), states
        assert all(state["agent"] == client for state in states), states
        if mode.startswith("subagent"):
            parent = next(state for state in states if state["role"] == "main")
            child = next(state for state in states if state["role"] == "subagent")
            assert child["cycle"] >= 1 and child["count"] >= 1, states
            assert parent["count"] == fixture.parent_requests and parent["cycle"] == 0 and parent["signals"] == 0, states
            assert not parent.get("turnLimitPending") and not parent.get("turnLimitErrors"), states
            assert child["session"] == parent["session"] and child["subagent"], states
            if mode == "subagent-strict-cap":
                child_kinds = [r['kind'] for r in report['sequence'] if r.get('child')]
                assert child_kinds[:5] == ['ordinary'] * 4 + ['compact'] and child_kinds[-1] == 'ordinary', report
                assert any(e['type'] == 'threshold-prompt' for e in child['events']), child
                assert not child.get('turnLimitErrors') and not child.get('failedResponses'), child
        else:
            assert states[0]["cycle"] == (2 if mode == "manual" else 1) and states[0]["count"] == 1, states
        if mode == "plugin":
            assert states[0]["signals"] >= 1, states
            if client.startswith("claude"):
                events = [e['type'] for e in states[0]['events']]
                assert events == ['request', 'request', 'threshold-prompt', 'compaction-start', 'summary-returned', 'compaction', 'request'], events
        if upstream_only:
            events = [e['type'] for e in states[0]['events']]
            assert 'threshold-prompt' not in events and 'turn-limit' in events and 'recovery-signal' in events, events
            assert events.index('turn-limit') < events.index('compaction-start') < events.index('compaction'), events
        report["pluginState"] = states[0] if len(states) == 1 else states
        report["clientModel"] = getattr(fixture, "client_model", "xingchiapi/probe")
        if app_client:
            report["appClient"] = app_client
        return report
    finally:
        if gateway.poll() is None:
            if os.name == "nt":
                subprocess.run(["taskkill", "/pid", str(gateway.pid), "/t", "/f"], capture_output=True, check=True, timeout=15)
            else:
                gateway.terminate()
            gateway.wait(timeout=15)
        log.close()


if __name__ == "__main__":
    print("CLIENT_SMOKE_ROOT", ROOT, flush=True)
    pairs = [("codex", "plugin"), ("claude", "plugin"), ("claude-desktop", "plugin"), ("claude", "turn-limit"), ("codex", "turn-limit"), ("claude-desktop", "upstream-http"), ("claude-desktop", "upstream-sse")]
    if len(sys.argv) > 1:
        pairs = [tuple(pair.split(":")) for pair in sys.argv[1:]]
    reports = [run_client(client, mode) for client, mode in pairs]
    output = PLUGIN / ".test-results" / "client-smoke.json"
    output.parent.mkdir(exist_ok=True)
    output.write_text(json.dumps({"root": str(ROOT), "reports": reports}, ensure_ascii=False, indent=2), encoding="utf-8")
    print("PASS: native compaction, turn-limit recovery and checkpoint reset were verified.")
    print("Report:", output)
