"""examples/receiver.py is what people copy, so it has to survive the whole simulator."""

from __future__ import annotations

import base64
import os
import pathlib
import socket
import subprocess
import sys
import time

from app.egress import Allow
from app.signatures import SourceKind
from app.simulator import simulate

EXAMPLE = pathlib.Path(__file__).parents[2] / "examples" / "receiver.py"
SECRET = "whsec_" + base64.b64encode(b"example-test-secret-0123").decode()


async def test_the_example_survives_the_simulator(tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    env = os.environ | {"HOOKDRILL_SECRET": SECRET, "PORT": str(port), "DATABASE": str(tmp_path / "example.db")}
    p = subprocess.Popen([sys.executable, str(EXAMPLE)], env=env, stdout=subprocess.DEVNULL)  # noqa: ASYNC220
    try:
        for _ in range(100):
            with socket.socket() as c:
                if c.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.05)  # noqa: ASYNC251
        base = f"http://localhost:{port}"
        report = await simulate(
            f"{base}/webhooks",
            SourceKind.standard,
            SECRET,
            allow=Allow("localhost"),
            key="k",
            probe_url=f"{base}/webhook-effects",
            count=60,
            rate=60,
        )
    finally:
        p.terminate()
        p.wait(10)
    bad = [r for r in report.results if r.status not in ("passed", "skipped")]
    assert not bad and len([r for r in report.results if r.status == "passed"]) >= 11, report.results
