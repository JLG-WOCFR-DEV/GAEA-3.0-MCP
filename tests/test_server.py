"""The server over MCP (in-process client): 13 tools, doctor, first-run setup, Gaea not found, the CLI."""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
import threading
from pathlib import Path

import pytest
from conftest import FAKE_GAEA, make_fake_gaea
from mcp.client.client import Client

from gaea_mcp import __version__, cli, setup
from gaea_mcp import config as config_module
from gaea_mcp.config import GAEA_NOT_FOUND_FIX, load_config
from gaea_mcp.core.errors import GaeaError
from gaea_mcp.core.templates import get_templates
from gaea_mcp.server import mcp

TOOLS = {
    "gaea", "catalog", "create", "inspect", "graph", "vars", "exports", "settings",
    "build", "jobs", "preview", "images", "files",
}  # fmt: skip


def call(tool: str, **args) -> str:
    async def run() -> str:
        async with Client(mcp) as client:
            return (await client.call_tool(tool, args)).content[0].text

    return asyncio.run(run())


def error(text: str) -> dict:
    data = json.loads(text)
    assert data["ok"] is False and data["fix"], text
    return data


def test_thirteen_tools_with_short_descriptions():
    async def run():
        async with Client(mcp) as client:
            return (await client.list_tools()).tools

    tools = asyncio.run(run())
    assert {t.name for t in tools} == TOOLS and len(tools) == 13
    assert all(t.description and "\n" not in t.description.strip() for t in tools)


def test_info_and_doctor_report_setup():
    info = call("gaea", action="info")
    assert f"gaea-mcp {__version__}" in info and "found by env" in info
    doctor = call("gaea", action="doctor")
    assert "Setup: ready" in doctor and "[ok] Gaea:" in doctor
    assert "Swarm help runs" in doctor  # fails here: the fake Gaea.Swarm.exe is an empty file
    assert len(doctor.splitlines()) <= 15


def test_setup_built_the_node_data_from_the_install(cfg):
    assert cfg.templates_file.is_file() and cfg.templates_file.is_relative_to(cfg.home)
    meta = setup.stored_meta(cfg)
    assert meta["gaea_version"] == "2.3.0.1" and meta["examples"] == 1
    assert meta["fingerprint"] == setup.fingerprint(cfg) and setup.is_current(cfg)
    templates = get_templates()
    assert len(templates.nodes) > 150 and {"Mountain", "Erosion2", "Export", "Volcano"} <= set(
        templates.nodes
    )
    assert not any(cfg.code_dir.rglob("node_templates.json"))  # nothing is written into the repository


def test_setting_up_while_the_setup_runs_then_ready(fresh_home, monkeypatch: pytest.MonkeyPatch):
    gate = threading.Event()
    real = setup.run

    def slow(cfg=None, force=False):
        gate.wait(30)
        return real(cfg, force)

    monkeypatch.setattr(setup, "run", slow)
    assert not fresh_home.templates_file.exists()
    setup.start(fresh_home)
    with pytest.raises(GaeaError) as caught:
        setup.wait_ready(fresh_home, timeout=0.05)
    assert caught.value.code == "setting_up" and "few seconds" in caught.value.fix
    answer = error(call("create", action="from_preset", preset="volcano"))  # a tool does not crash
    assert answer["code"] == "setting_up"
    assert "still running" in call("gaea", action="doctor")
    gate.set()
    setup.wait_ready(fresh_home, timeout=60)
    assert fresh_home.templates_file.is_file() and "Setup: ready" in call("gaea", action="doctor")


def test_node_data_is_rebuilt_when_the_gaea_version_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    gaea = make_fake_gaea(tmp_path / "Gaea 2")
    env = {"GAEA_PATH": str(gaea), "GAEA_MCP_HOME": str(tmp_path / "home")}
    cfg = load_config(env, registry=lambda: [])
    assert "built" in setup.run(cfg) and setup.run(cfg) == "node data is up to date"
    (gaea / "whatsnew.md").write_text("# Gaea 2.4.0.0\n", encoding="utf-8")
    assert not setup.is_current(cfg)
    assert "built" in setup.run(cfg) and setup.stored_meta(cfg)["gaea_version"] == "2.4.0.0"


def test_setup_learns_from_the_users_own_captures(tmp_path: Path):
    """A Gaea-saved terrain in data\\captures is harvested like an example (here: one this server wrote)."""
    made = call("create", action="from_preset", preset="alpine_peaks", seed=7, name="learn")
    source = next(Path(line.split(": ", 1)[1]) for line in made.splitlines() if ".terrain" in line)
    gaea = make_fake_gaea(tmp_path / "Gaea 2")
    cfg = load_config({"GAEA_PATH": str(gaea), "GAEA_MCP_HOME": str(tmp_path / "home")}, registry=lambda: [])
    cfg.captures_dir.mkdir(parents=True)
    shutil.copyfile(source, cfg.captures_dir / "mine.terrain")
    assert "1 captures" in setup.run(cfg)
    data = json.loads(cfg.templates_file.read_text(encoding="utf-8"))
    assert data["meta"]["captures"] == ["mine"] and data["meta"]["nodes_seen"] > 2


def test_setup_fails_cleanly_without_examples(tmp_path: Path):
    gaea = make_fake_gaea(tmp_path / "Gaea 2")
    (gaea / "Examples" / "Empty.terrain").unlink()
    cfg = load_config({"GAEA_PATH": str(gaea), "GAEA_MCP_HOME": str(tmp_path / "home")}, registry=lambda: [])
    with pytest.raises(GaeaError) as caught:
        setup.run(cfg)
    assert caught.value.code == "examples_missing"


def test_every_tool_says_how_to_fix_a_missing_gaea(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = load_config({"GAEA_MCP_HOME": str(tmp_path / "home")}, registry=lambda: [])
    assert not cfg.gaea_found
    monkeypatch.setattr(config_module, "_config", cfg)
    calls = {
        "catalog": {"action": "list_nodes"},
        "create": {"action": "from_preset", "preset": "volcano"},
        "inspect": {"action": "summary", "file": "x"},
        "graph": {"action": "auto_layout", "file": "x"},
        "vars": {"action": "list", "file": "x"},
        "exports": {"action": "list", "file": "x"},
        "settings": {"action": "list", "file": "x"},
        "build": {"action": "start", "file": "x"},
        "jobs": {"action": "queue"},
        "preview": {"action": "image"},
        "images": {"action": "prepare", "image_path": "x"},
        "files": {"action": "list"},
    }
    for tool, args in calls.items():
        answer = error(call(tool, **args))
        assert answer["code"] == "gaea_not_found", (tool, answer)
        assert answer["fix"] == GAEA_NOT_FOUND_FIX and "GAEA_PATH" in answer["fix"]
    doctor = call("gaea", action="doctor")  # the status tool still answers
    assert doctor.startswith("doctor: FAIL") and "NOT FOUND" in doctor and "GAEA_PATH" in doctor


def test_cli_version_and_help(capsys: pytest.CaptureFixture[str]):
    assert cli.main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == f"gaea-mcp {__version__}"
    assert cli.main(["--help"]) == 0 and "doctor" in capsys.readouterr().out
    assert cli.main(["--frobnicate"]) == 2


def test_cli_refuses_other_systems_clearly(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setattr(sys, "platform", "linux")
    assert cli.main([]) == 1
    assert "Windows only" in capsys.readouterr().err


def test_cli_doctor_prints_the_checks(capsys: pytest.CaptureFixture[str]):
    code = cli.main(["doctor"])
    out = capsys.readouterr().out
    assert out.startswith("doctor:") and "Setup: ready" in out and str(FAKE_GAEA) in out
    assert code == 1  # the fake Gaea cannot run Swarm help
