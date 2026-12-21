"""Shared pieces of the tools: short results, one-line errors, open → edit → validate → save.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from ..config import GAEA_NOT_FOUND_FIX, Config, get_config
from ..core.errors import GaeaError, failure_of
from ..core.sandbox import save_terrain
from ..core.serializer import read_terrain
from ..core.validator import check

log = logging.getLogger("gaea_mcp.tools")
T = TypeVar("T")

MAX_LINES = 15
MAX_WARNINGS = 4


def to_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def reply(lines: list[str], limit: int = MAX_LINES) -> str:
    """At most ``limit`` lines; the rest is counted on the last line."""
    lines = [line for line in lines if line]
    if len(lines) > limit:
        lines = [*lines[: limit - 1], f"+{len(lines) - limit + 1} more lines"]
    return "\n".join(lines)


def guard(tool: str, action: str, work: Callable[[], str]) -> str:
    """Run a tool action; every failure comes back as one line: {ok:false, code, message, fix}."""
    log.info("%s action=%s", tool, action)
    try:
        require_gaea()
        return work()
    except Exception as exc:  # noqa: BLE001 - a tool never raises: {ok:false, code, message, fix}
        return failed(tool, action, exc)


def require_gaea(cfg: Config | None = None) -> None:
    """``gaea_not_found`` when there is no Gaea to work with: every tool says so, with the fix."""
    cfg = cfg or get_config()
    if not cfg.gaea_found:
        found = cfg.gaea_source != "not found"
        where = (
            f"No Gaea.Swarm.exe in {cfg.gaea_path}"
            if found
            else "Gaea 3 (or Gaea 2) was not found on this computer"
        )
        raise GaeaError("gaea_not_found", where, GAEA_NOT_FOUND_FIX)


def failed(tool: str, action: str, exc: BaseException) -> str:
    """The one-line ``{ok:false, code, message, fix}`` of an exception; unexpected ones go to the log."""
    error = failure_of(exc)
    if error.code == "internal":
        log.error("%s action=%s failed", tool, action, exc_info=exc)
    else:
        log.info("%s action=%s -> %s", tool, action, error.code)
    return error.line()


def need(value: T | None, name: str, action: str) -> T:
    if value is None or value == "":
        raise GaeaError("missing_argument", f"{action} needs {name}", f"pass {name}")
    return value


def warning_lines(warnings: list[str]) -> list[str]:
    """Warnings without repeats; more than ``MAX_WARNINGS`` are counted."""
    unique = list(dict.fromkeys(warnings))
    shown = [f"warning: {w}" for w in unique[:MAX_WARNINGS]]
    if len(unique) > MAX_WARNINGS:
        shown.append(f"warning: +{len(unique) - MAX_WARNINGS} more (inspect validate)")
    return shown


def size_lines(cfg: Config | None = None, fresh: bool = False) -> list[str]:
    """The one-line warning once the sandbox is above ``SANDBOX_MAX_GB``."""
    from ..core.housekeeping import size_warning

    found = size_warning(cfg or get_config(), fresh)
    return [f"warning: {found}"] if found else []


def open_terrain(file: str, cfg: Config | None = None) -> tuple[Path, dict[str, Any]]:
    from ..core.sandbox import resolve_terrain

    path = resolve_terrain(file, cfg or get_config())
    return path, read_terrain(path)


def save(
    doc: dict[str, Any],
    name: str,
    action: str,
    source: Path | None,
    save_to: str | None,
    warnings: list[str],
    cfg: Config | None = None,
) -> tuple[Path, list[str]]:
    """Validate, then write the next version; returns the path and the warning lines.

    Errors stop the save (``validation_failed``). Validator warnings about unverified keys repeat the
    engine's own warnings, so they are left out here.
    """
    cfg = cfg or get_config()
    issues = check(doc, cfg)
    skip = ("unverified_param", "no_template", "unknown_param", "unknown_port", "no_parent", "duplicate_port")
    notes = warnings + [i.message for i in issues if i.code not in skip]
    path = save_terrain(doc, name, action, source=source, save_to=save_to, cfg=cfg)
    return path, warning_lines(notes) + size_lines(cfg)
