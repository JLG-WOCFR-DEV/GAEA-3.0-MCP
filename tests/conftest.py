"""Shared fixtures. These tests need neither a Gaea install nor any Gaea file.

Before ``gaea_mcp`` is imported, the environment is pointed at a throwaway data folder and at a **fake**
Gaea folder (an empty ``Nodes.json``, one node-less example made from the package's own empty terrain,
an empty file named ``Gaea.Swarm.exe``). The first-run setup then builds its node data from the facts
shipped with the package, exactly as it does for a real install. Nothing is ever started from the fake
folder, and nothing touches the user's real data folder.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BASE = Path(tempfile.mkdtemp(prefix="gaea-mcp-tests-"))
FAKE_GAEA = BASE / "Fake Gaea & 2"
HOME = BASE / "home & data"


def make_fake_gaea(folder: Path, version: str = "2.3.0.1") -> Path:
    (folder / "Resources").mkdir(parents=True)
    (folder / "Examples").mkdir()
    (folder / "Resources" / "Nodes.json").write_text("[]", encoding="utf-8")
    (folder / "whatsnew.md").write_text(f"# Gaea {version}\n", encoding="utf-8")
    (folder / "Gaea.Swarm.exe").write_bytes(b"")
    empty = ROOT / "src" / "gaea_mcp" / "data" / "empty_terrain.json"
    shutil.copyfile(empty, folder / "Examples" / "Empty.terrain")
    return folder


make_fake_gaea(FAKE_GAEA)
for name in [n for n in os.environ if n.startswith("GAEA_")]:
    del os.environ[name]
os.environ["GAEA_PATH"] = str(FAKE_GAEA)
os.environ["GAEA_MCP_HOME"] = str(HOME)

from gaea_mcp import config as config_module  # noqa: E402
from gaea_mcp import setup  # noqa: E402
from gaea_mcp.config import Config, get_config  # noqa: E402


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    import logging

    logging.shutdown()
    shutil.rmtree(BASE, ignore_errors=True)


@pytest.fixture(scope="session", autouse=True)
def _node_data() -> None:
    """The first-run setup, once for the whole run."""
    setup.wait_ready(get_config(), timeout=120)


@pytest.fixture
def cfg() -> Config:
    return get_config()


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    """A folder outside the data folder, with a space and an ampersand in its name."""
    folder = tmp_path / "my terrains & tests"
    folder.mkdir()
    return folder


@pytest.fixture
def fresh_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    """A config with its own empty data folder (same fake Gaea); the setup state is reset around it."""
    env = {"GAEA_PATH": str(FAKE_GAEA), "GAEA_MCP_HOME": str(tmp_path / "fresh home")}
    made = config_module.load_config(env, registry=lambda: [])
    monkeypatch.setattr(config_module, "_config", made)
    saved = setup._status
    setup.reset()
    yield made
    setup.reset()
    setup._status = saved
    if saved.state == "ready":
        setup._done.set()
