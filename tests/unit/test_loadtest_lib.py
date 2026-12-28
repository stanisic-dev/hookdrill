"""The benchmark script used to end with `|| true`: a crashed k6 or a crossed threshold looked like success."""

import pathlib
import subprocess

import pytest


def run(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", f"set -euo pipefail; . loadtest/lib.sh; {script}"], capture_output=True, text=True, check=False
    )


def test_all_green_exits_zero():
    r = run("check_k6 a 0; check_k6 b 0; finish")
    assert r.returncode == 0 and "BENCHMARK PASSED" in r.stdout


def test_crossed_threshold_is_reported_and_fails_at_the_end():
    r = run("check_k6 a 99; check_k6 b 0; echo later-scenario-ran; finish")
    assert r.returncode == 1
    assert "later-scenario-ran" in r.stdout
    assert "thresholds crossed in: a" in r.stderr


@pytest.mark.parametrize("code", [1, 107, 137])
def test_broken_k6_stops_at_once_with_its_exit_code(code):
    r = run(f"check_k6 a {code}; echo must-not-run; finish")
    assert r.returncode == code
    assert "must-not-run" not in r.stdout


def test_run_sh_does_not_swallow_k6_errors():
    lines = [ln for ln in pathlib.Path("loadtest/run.sh").read_text().splitlines() if "k6" in ln]
    assert lines and not any("|| true" in ln for ln in lines)
