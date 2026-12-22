"""docker-entrypoint.sh: both planes start Gunicorn with one shared SECRET_KEY.

No Docker needed: the script runs under `sh` with stub `python` and `gunicorn` commands on PATH.
The `python` stub ignores `manage.py` calls and runs anything else with the real interpreter; the
`gunicorn` stub prints the arguments and key it was started with.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ENTRYPOINT = Path(__file__).resolve().parents[1] / "docker-entrypoint.sh"
pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX sh")


@pytest.fixture
def stubs(tmp_path: Path) -> Path:
    python = tmp_path / "python"
    python.write_text(
        f'#!/bin/sh\nif [ "$1" = manage.py ]; then exit 0; fi\nexec "{sys.executable}" "$@"\n'
    )
    gunicorn = tmp_path / "gunicorn"
    gunicorn.write_text('#!/bin/sh\necho "args=$*"\necho "key=${SANDBOX_SECRET_KEY:-}"\n')
    for stub in (python, gunicorn):
        stub.chmod(0o755)
    return tmp_path


def start(stubs: Path, command: str, **env: str) -> dict[str, str]:
    environ = {"PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}", **env}
    out = subprocess.run(
        ["sh", str(ENTRYPOINT), command], env=environ, capture_output=True, text=True, check=True
    ).stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


@pytest.mark.parametrize("command,port", [("serve", "8000"), ("control", "8001")])
def test_each_plane_exports_one_key_for_its_workers(stubs, command, port):
    started = start(stubs, command)
    assert f"0.0.0.0:{port}" in started["args"]
    assert len(started["key"]) >= 50


@pytest.mark.parametrize("command", ["serve", "control"])
def test_a_configured_key_is_kept(stubs, command):
    assert start(stubs, command, SANDBOX_SECRET_KEY="k" * 60)["key"] == "k" * 60
