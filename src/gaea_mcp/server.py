"""gaea-mcp server: FastMCP app (``MCPServer`` in mcp 2.x) over stdio.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

Nothing here may write to stdout: it carries MCP traffic only.
"""

from __future__ import annotations

import logging
import subprocess
import uuid
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp_types import LATEST_PROTOCOL_VERSION
from pydantic import Field

from . import __author__, __contact__, __version__, prompts, setup
from .config import (
    GAEA_NOT_FOUND_FIX,
    TESTED_GAEA_VERSIONS,
    Config,
    ensure_dirs,
    gaea_version,
    get_config,
)
from .core.crashes import crash_lines
from .logging_setup import setup_logging, tail_log
from .strict import make_strict
from .tools import build as build_tool
from .tools import catalog as catalog_tool
from .tools import create as create_tool
from .tools import exports as exports_tool
from .tools import files as files_tool
from .tools import graph as graph_tool
from .tools import images as images_tool
from .tools import inspect_tool
from .tools import preview as preview_tool
from .tools import settings as settings_tool
from .tools import vars as vars_tool
from .tools.common import failed

# The data folders first (the log lives there); logging before MCPServer() so the SDK's basicConfig
# finds handlers in place.
_not_made = ensure_dirs(get_config())
log = setup_logging(get_config())
for _line in _not_made:
    log.warning("could not create %s", _line)

mcp = MCPServer(
    "gaea-mcp",
    title="Gaea MCP",
    description=f"MCP server for QuadSpinner Gaea 3 (and Gaea 2). Author: {__author__} <{__contact__}>",
    version=__version__,
    log_level=get_config().log_level.upper(),  # type: ignore[arg-type]
)

GaeaAction = Literal["info", "doctor", "logs", "config"]


def _mark(ok: bool) -> str:
    return "ok" if ok else "MISSING"


def _writable(folder: Path) -> bool:
    probe = folder / f".write-test-{uuid.uuid4().hex}"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def _swarm_help(cfg: Config) -> tuple[bool, str]:
    """Run Swarm's help (``help`` in Gaea 2, ``--Help`` in Gaea 3); returns (ok, short note).

    Gaea 3's Swarm prints its usage and exits 2 (also for ``--Version``); Gaea 2's exits 0.
    """
    if not cfg.swarm_exe.is_file():
        return False, "Gaea.Swarm.exe not found"
    g3 = cfg.major >= 3
    try:
        proc = subprocess.run(  # noqa: S603 - list args, no shell
            [str(cfg.swarm_exe), "--Help" if g3 else "help"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=cfg.swarm_help_timeout_s,
            cwd=str(cfg.gaea_path),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"timed out after {cfg.swarm_help_timeout_s:g} s"
    except OSError as exc:
        return False, str(exc)
    text = proc.stdout.decode("utf-8", errors="replace")
    if g3:
        ok = proc.returncode in (0, 2) and "--Filename" in text and "--Resolution" in text
    else:
        ok = proc.returncode == 0 and "--buildpath" in text
    return ok, f"exit {proc.returncode}" if ok else f"exit {proc.returncode}, unexpected output"


def _gaea_line(cfg: Config) -> str:
    if cfg.gaea_found:
        return f"Gaea: {cfg.gaea_path} [ok, found by {cfg.gaea_source}]"
    if cfg.gaea_source == "not found":
        return "Gaea: NOT FOUND | fix: " + GAEA_NOT_FOUND_FIX
    return (
        f"Gaea: {cfg.gaea_path} [MISSING Gaea.Swarm.exe, from {cfg.gaea_source}] | fix: " + GAEA_NOT_FOUND_FIX
    )


def _info(cfg: Config) -> list[str]:
    return [
        f"gaea-mcp {__version__} | MCP spec {LATEST_PROTOCOL_VERSION} | stdio",
        f"Author: {__author__} <{__contact__}>",
        _gaea_line(cfg),
        f"Gaea version: {gaea_version(cfg)} (tested: {', '.join(TESTED_GAEA_VERSIONS)})",
        f"Data folder: {cfg.home} [{_mark(cfg.home.is_dir())}]",
        f"Sandbox: {cfg.sandbox_dir} [{_mark(cfg.sandbox_dir.is_dir())}]",
        f"Projects: {'; '.join(str(p) for p in cfg.promote_dirs)}",
        f"Logs: {cfg.log_dir} [{_mark(cfg.log_dir.is_dir())}]",
        f"Code: {cfg.code_dir} (never written)",
        setup.status_line(cfg)[1],
    ]


def _version_guard(version: str) -> list[str]:
    """Everything in this server was measured on given Gaea versions; say so on another."""
    if version in TESTED_GAEA_VERSIONS:
        return [f"[ok] Gaea version {version} (a tested one)"]
    return [
        f"[WARN] Gaea version {version} is not a tested one ({', '.join(TESTED_GAEA_VERSIONS)}): untested, "
        "results may differ (the node data was rebuilt for it)"
    ]


def _doctor(cfg: Config) -> list[str]:
    version = gaea_version(cfg)
    swarm_ok, swarm_note = _swarm_help(cfg)
    setup_ok, setup_note = setup.status_line(cfg)
    home_ok = not cfg.is_protected(cfg.home)
    checks: list[tuple[bool, str]] = [
        (cfg.gaea_found, _gaea_line(cfg)),
        (cfg.gaea_exe.is_file(), "Gaea.exe present (files open_in_gaea)"),
        (cfg.nodes_json.is_file(), f"Node list present ({cfg.nodes_json.name})"),
        (swarm_ok, f"Swarm help runs ({swarm_note})"),
        (setup_ok, setup_note),
        (_writable(cfg.log_dir), f"Logs writable: {cfg.log_dir}"),
        (_writable(cfg.sandbox_dir), f"Sandbox writable: {cfg.sandbox_dir}"),
        (
            home_ok,
            f"Data folder: {cfg.home}"
            + ("" if home_ok else " is inside the Gaea or code folder | fix: set GAEA_MCP_HOME elsewhere"),
        ),
    ]
    failed = sum(1 for ok, _ in checks if not ok)
    guard = _version_guard(version) if cfg.gaea_found else []
    crashes = crash_lines(cfg) if cfg.gaea_found else []
    if failed:
        head = f"doctor: FAIL ({failed} of {len(checks)} checks)"
    else:
        head = "doctor: WARN (Gaea version)" if guard[0].startswith("[WARN]") else "doctor: PASS"
    return [head] + [f"[{'ok' if ok else 'FAIL'}] {text}" for ok, text in checks] + guard + crashes


@mcp.tool(name="gaea", structured_output=False)
def gaea(
    action: Annotated[GaeaAction, Field(description="info | doctor | logs | config")],
    lines: Annotated[int, Field(ge=1, le=200, description="logs only: number of lines")] = 20,
) -> str:
    """Server status: info (paths, versions), doctor (health and setup checks), logs (log tail), config."""
    cfg = get_config()
    log.info("gaea action=%s", action)
    try:
        if action == "info":
            out = _info(cfg)
        elif action == "doctor":
            out = _doctor(cfg)
        elif action == "logs":
            out = tail_log(cfg, lines) or [f"Log is empty: {cfg.log_file}"]
        else:
            out = cfg.as_lines()
    except Exception as exc:  # noqa: BLE001 - a tool never raises
        return failed("gaea", action, exc)
    return "\n".join(out)


make_strict(mcp, "gaea")
catalog_tool.register(mcp)
create_tool.register(mcp)
inspect_tool.register(mcp)
graph_tool.register(mcp)
build_tool.register(mcp)
preview_tool.register(mcp)
files_tool.register(mcp)
images_tool.register(mcp)
vars_tool.register(mcp)
exports_tool.register(mcp)
settings_tool.register(mcp)
prompts.register(mcp)


def main() -> None:
    """Run the stdio MCP server. The first-run setup (node data) starts in the background."""
    cfg = get_config()
    log.info(
        "gaea-mcp %s starting (MCP %s, Gaea %s [%s], data %s)",
        __version__,
        LATEST_PROTOCOL_VERSION,
        cfg.gaea_path,
        cfg.gaea_source,
        cfg.home,
    )
    if cfg.gaea_found:
        setup.start(cfg)
    else:
        log.warning("Gaea not found: %s", GAEA_NOT_FOUND_FIX)
    try:
        mcp.run("stdio")
    except Exception:
        logging.getLogger(__name__).exception("gaea-mcp stopped with an error")
        raise


def doctor_lines(wait_s: float = 120.0) -> list[str]:
    """``gaea-mcp doctor``: run the setup now (waiting for it), then the health checks."""
    cfg = get_config()
    if cfg.gaea_found:
        try:
            setup.wait_ready(cfg, timeout=wait_s)
        except Exception:  # noqa: BLE001 - the doctor lines say what is wrong
            log.debug("setup not ready", exc_info=True)
    return _doctor(cfg)


if __name__ == "__main__":
    main()
