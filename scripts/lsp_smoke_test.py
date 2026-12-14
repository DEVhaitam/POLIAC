#!/usr/bin/env python3
"""
Manual LSP smoke test: launches `poliac --stdio`, sends `initialize`, prints
whatever the server sends back. Talking LSP by hand means framing messages
with a Content-Length header yourself -- this just does that part for you.

Usage:
    PYTHONPATH=src python3 scripts/lsp_smoke_test.py [workspace_root]
"""

import json
import subprocess
import sys
import threading


def make_message(obj: dict) -> bytes:
    body = json.dumps(obj).encode()
    return f"Content-Length: {len(body)}\r\n\r\n".encode() + body


def read_message(stream) -> dict | None:
    header = b""
    while not header.endswith(b"\r\n\r\n"):
        chunk = stream.read(1)
        if not chunk:
            return None
        header += chunk
    length = int(header.decode().split("Content-Length:")[1].split("\r\n")[0].strip())
    return json.loads(stream.read(length))


def main() -> None:
    root = sys.argv[1] if len(sys.argv) > 1 else "."
    proc = subprocess.Popen(
        [sys.executable, "-m", "poliac", "--stdio"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    proc.stdin.write(
        make_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "processId": None,
                    "rootUri": None,
                    "rootPath": root,
                    "capabilities": {},
                },
            }
        )
    )
    proc.stdin.flush()

    messages: list[dict] = []

    def reader() -> None:
        for _ in range(2):  # initialize -> one showMessage (maybe) + one response
            msg = read_message(proc.stdout)
            if msg is None:
                break
            messages.append(msg)

    t = threading.Thread(target=reader)
    t.start()
    t.join(timeout=10)

    for msg in messages:
        label = msg.get("method") or f"response (id={msg.get('id')})"
        print(f"--- {label} ---")
        print(json.dumps(msg, indent=2))

    proc.terminate()
    try:
        _, err = proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        _, err = proc.communicate()
    if err:
        print("--- stderr ---", file=sys.stderr)
        print(err.decode(), file=sys.stderr)


if __name__ == "__main__":
    main()
