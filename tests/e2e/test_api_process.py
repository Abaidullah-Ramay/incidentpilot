"""Clean-start smoke: seed into a temp runtime, launch the real API process on a free port, run one investigation."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

PROJECT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.e2e


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="module")
def api(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    runtime = tmp_path_factory.mktemp("e2e-runtime")
    port = _free_port()
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith(("INCIDENTPILOT_", "ANTHROPIC_"))},
        "INCIDENTPILOT_RUNTIME_DIR": str(runtime),
        "INCIDENTPILOT_API_PORT": str(port),
        "INCIDENTPILOT_MODE": "fixture",
    }
    cli = [sys.executable, "-m", "incidentpilot.cli"]
    seed = subprocess.run([*cli, "seed"], cwd=PROJECT, env=env, capture_output=True, text=True, timeout=120)
    assert seed.returncode == 0, seed.stderr
    assert "matches committed manifest" in seed.stdout
    proc = subprocess.Popen([*cli, "api"], cwd=PROJECT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{base}/readyz", timeout=1).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            time.sleep(0.2)
        else:
            pytest.fail("API did not become ready")
        yield base
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_investigation_over_http(api: str) -> None:
    r = httpx.post(f"{api}/investigations", json={"case_id": "INC-2401"}, timeout=5)
    assert r.status_code == 202
    run_id = r.json()["run_id"]
    for _ in range(200):
        body = httpx.get(f"{api}/investigations/{run_id}", timeout=5).json()
        if body["status"] in {"completed", "failed"}:
            break
        time.sleep(0.1)
    assert body["status"] == "completed"
    assert body["report"]["root_cause"] == "db_pool_exhaustion"
    assert body["mode"] == "fixture"
