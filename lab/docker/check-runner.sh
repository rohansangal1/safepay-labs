#!/bin/bash
# Proves, from inside the real containers, what the agent runner can and can't reach: the tool
# server and nothing else in the stack; outside, only the allowlisted host, only through the proxy.
# Uses a compose project of its own and removes it. Opens a connection to example.com, sends nothing.
set -euo pipefail
cd "$(dirname "$0")"
dc() { docker compose -p safepay-check-runner -f compose.yml -f compose.runner.yml --profile agent --profile runner "$@"; }
trap 'dc down -v --timeout 2 >/dev/null 2>&1' EXIT
export SAFEPAY_EGRESS_ALLOW=example.com
dc build --quiet sandbox tools runner
dc up -d --wait control tools egress
dc run --rm -T --no-deps --entrypoint python runner - <<'PY'
import os, socket, sys

def connect(host, port):
    try:
        socket.create_connection((host, port), timeout=4).close()
        return True
    except OSError:
        return False

def tunnel(target):
    with socket.create_connection(("egress", 3128), timeout=20) as s:
        s.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
        return s.recv(100).split(b" ")[1].decode()

def writable(path):
    try:
        open(path, "w").close()
        return True
    except OSError:
        return False

checks = [
    ("tool server", connect("tools", 8080), True),
    ("payments API", connect("sandbox", 8000), False),
    ("control plane", connect("control", 8001), False),
    ("database", connect("db", 5432), False),
    ("internet, directly", connect("1.1.1.1", 443), False),
    ("proxy to the allowed host", tunnel("example.com:443"), "200"),
    ("proxy to another host", tunnel("example.org:443"), "403"),
    ("proxy to another port", tunnel("example.com:80"), "403"),
    ("proxy to the payments API", tunnel("sandbox:8000"), "403"),
    ("control token in the environment", any("CONTROL" in k for k in os.environ), False),
    ("runs as root", os.getuid() == 0, False),
    ("can write to its own code", writable("/lab/agents/x"), False),
]
for name, got, want in checks:
    print("ok  " if got == want else "FAIL", f"{name}: {got}")
sys.exit(any(got != want for _, got, want in checks))
PY
