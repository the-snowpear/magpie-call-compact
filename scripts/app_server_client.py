"""Run an isolated Codex app-server turn with a caller-selected client name."""
import json
import queue
import subprocess
import threading
import time
from tempfile import TemporaryFile


def run_app_server(binary, env, work, client_name, prompt, timeout):
    command = [binary, "app-server"]
    messages = []
    inbox = queue.Queue()
    deadline = time.monotonic() + timeout

    with TemporaryFile(mode="w+", encoding="utf-8") as errors:
        process = subprocess.Popen(
            command, cwd=work, env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=errors, text=True,
            encoding="utf-8", bufsize=1,
        )

        def read_messages():
            for line in process.stdout:
                inbox.put(json.loads(line))

        reader = threading.Thread(target=read_messages, daemon=True)
        reader.start()

        def send(message):
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()

        def receive_until(predicate):
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Codex app-server turn timed out")
                message = inbox.get(timeout=remaining)
                messages.append(message)
                if "error" in message:
                    raise RuntimeError(message["error"])
                if predicate(message):
                    return message

        try:
            send({"id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": client_name, "title": client_name, "version": "1.0.0"},
                "capabilities": {"experimentalApi": True},
            }})
            receive_until(lambda message: message.get("id") == 1)
            send({"method": "initialized"})
            send({"id": 2, "method": "thread/start", "params": {
                "cwd": str(work), "model": "xingchiapi/probe", "modelProvider": "fixture",
                "approvalPolicy": "never", "sandbox": "danger-full-access",
            }})
            started = receive_until(lambda message: message.get("id") == 2)
            thread_id = started["result"]["thread"]["id"]
            send({"id": 3, "method": "turn/start", "params": {
                "threadId": thread_id, "input": [{"type": "text", "text": prompt}],
            }})
            receive_until(lambda message: message.get("id") == 3)
            completed = receive_until(lambda message: message.get("method") == "turn/completed")
            status = completed["params"]["turn"]["status"]
        finally:
            process.terminate()
            process.wait(timeout=10)
            reader.join(timeout=1)
            process.stdin.close()
            process.stdout.close()

        errors.seek(0)
        return subprocess.CompletedProcess(
            command, 0 if status == "completed" else 1,
            stdout="\n".join(json.dumps(message) for message in messages), stderr=errors.read(),
        )
