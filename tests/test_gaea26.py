"""GAEA 3.0 - MCP 2.6.0 tests: builds and the PC's sleep, crashes of the Gaea window."""

from __future__ import annotations

import dataclasses
import os
import sys
import time
from pathlib import Path

import pytest

from gaea_mcp import __version__
from gaea_mcp.config import Config, load_config
from gaea_mcp.core import crashes, power, swarm


def test_version():
    assert __version__ == "2.6.0"


def _job(cfg: Config, folder: Path, monkeypatch: pytest.MonkeyPatch, code: str, limit: float) -> swarm.Job:
    """One job whose "Swarm" is a small Python program, in a worker of its own."""
    monkeypatch.setattr(swarm, "swarm_command", lambda *a, **k: [sys.executable, "-c", code])
    terrain = cfg.examples_dir / "Empty.terrain"
    manager = swarm.JobManager(cfg)
    job = swarm.Job(id="j-sleep", terrain=str(terrain), buildpath=str(folder / "build"), timeout_s=limit)
    manager.wait(manager.submit(job), 20)
    return job


def test_sleep_is_not_counted_in_the_limit(cfg: Config, outside: Path, monkeypatch: pytest.MonkeyPatch):
    out = outside / "build" / "height.png"
    code = f"import time; time.sleep(3); open({str(out)!r}, 'wb').write(b'x')"
    start, real = time.time(), power.awake_time()
    # the PC "sleeps" nine tenths of the time: 3 s on the wall clock are 0.3 s of work
    monkeypatch.setattr(swarm, "awake_time", lambda: real + (time.time() - start) / 10)
    job = _job(cfg, outside, monkeypatch, code, limit=1.5)
    assert job.state == "done", job.message
    assert job.slept_s > 2 and "slept" in job.message


def test_limit_still_stops_a_build(cfg: Config, outside: Path, monkeypatch: pytest.MonkeyPatch):
    job = _job(cfg, outside, monkeypatch, "import time; time.sleep(30)", limit=0.5)
    assert job.state == "timeout" and job.slept_s == 0


@pytest.mark.skipif(sys.platform != "win32", reason="Windows power request")
@pytest.mark.parametrize("wanted", [True, False])
def test_keep_awake_is_held_then_released(wanted: bool):
    def held() -> bool:  # the call returns the state before it: read it, then put it back
        import ctypes

        call = ctypes.WinDLL("kernel32").SetThreadExecutionState
        call.argtypes, call.restype = [ctypes.c_uint32], ctypes.c_uint32
        before = call(power.ES_CONTINUOUS)
        call(before | power.ES_CONTINUOUS)
        return bool(before & power.ES_SYSTEM_REQUIRED)

    with power.keep_awake(wanted):
        assert held() is wanted
    assert not held()


@pytest.mark.parametrize(("text", "value"), [("0", False), ("false", False), ("1", True), ("yes", True)])
def test_keep_awake_setting(tmp_path: Path, text: str, value: bool):
    env = {"GAEA_MCP_HOME": str(tmp_path), "GAEA_MCP_KEEP_AWAKE": text}
    assert load_config(env, registry=lambda: []).keep_awake is value


def test_doctor_explains_a_crash_of_the_window(cfg: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    here = dataclasses.replace(cfg, gaea_path=tmp_path)
    monkeypatch.setattr(crashes, "diagnostics_windows", lambda: 37)
    assert crashes.last_crash(here) is None
    logs = tmp_path / "Data" / "Logs"
    logs.mkdir(parents=True)
    old, new = logs / "CRASH_Error_2026-12-01_10-00-00.txt", logs / "CRASH_Error_2026-12-22_21-35-25.txt"
    old.write_text("SomethingElse", encoding="utf-8")
    os.utime(old, (time.time() - 20 * 86400,) * 2)
    assert crashes.last_crash(here) is None  # too old
    new.write_text("GLFWException: WGL: Failed to make context current: x\n  at A", encoding="utf-8")
    lines = crashes.crash_lines(here)
    assert "goes to sleep" in lines[0] and new.name in lines[0]
    assert lines[1].startswith("[WARN] 37 ")
