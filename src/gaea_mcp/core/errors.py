"""Typed errors: every failure a tool reports is ``{ok: false, code, message, fix}`` on one line.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

- ``GaeaError`` is the one exception the core raises; a tool never lets an exception out: ``failure_of``
  turns any exception into a ``GaeaError`` and ``line()`` is what the model reads.
- ``fix`` is never empty: an error raised without one gets the fix of its code from ``FIXES``, then of
  its family (``unknown_``, ``bad_`` …), then the general one.
- ``PLAN_ROWS`` maps every row of the design's error table to its code. Rows of group A (and A6, B6, B8,
  B10, F1, F3, F4) cannot be raised by a running tool: they happen before the server runs or are prevented by
  design. Their codes exist for the README and for ``gaea doctor``.
"""

from __future__ import annotations

import json
import subprocess
from typing import Any

from ..config import GAEA_NOT_FOUND_FIX

GENERAL_FIX = "run gaea doctor and read the log (gaea logs)"

# Default fix per code, used when the raising code passes none.
FIXES: dict[str, str] = {
    # A. setup
    "uv_not_found": "put the full path of uv.exe as command in the MCP config, quit Claude from the tray "
    "and start it again",
    "stdout_polluted": "nothing but MCP traffic may reach stdout: log to the log file or stderr, search "
    "the code for print(",
    "gaea_not_found": GAEA_NOT_FOUND_FIX,
    "wrong_interpreter": "start the server through uv: uv --directory <gaea-mcp folder> run gaea-mcp",
    "server_start_failed": "run `uv --directory <gaea-mcp folder> run gaea-mcp doctor` by hand",
    "duplicate_server": "remove the old server: claude mcp remove gaea",
    "swarm_missing": GAEA_NOT_FOUND_FIX,
    "nodes_json_missing": "check GAEA_PATH (gaea doctor): Resources/Nodes.json must exist in the Gaea folder",
    "templates_missing": "restart the server: the node data is rebuilt at start (gaea doctor shows it)",
    "setting_up": "try again in a few seconds (gaea doctor shows the progress)",
    "setup_failed": "gaea doctor and gaea logs show why; fix it and restart the server",
    "examples_missing": "the node data is learned from Gaea's own example files: repair the Gaea install",
    "templates_format": "delete data\\node_templates.json in the data folder and restart the server",
    "skeleton_missing": "the gaea-mcp files are incomplete: download or clone the repository again",
    # B. file read / write
    "bad_json": "the file is not a .terrain Gaea can read: open it in Gaea and save it again, or go "
    "back to an older version (files versions)",
    "bad_terrain": "open the file in Gaea and save it again, or use an older version (files versions)",
    "dangling_ref": "the file is damaged: use an older version (files versions, files restore)",
    "duplicate_id": "the file is damaged: use an older version (files versions, files restore)",
    "validation_failed": "inspect validate lists every problem with its fix; nothing was written",
    "unknown_param": "catalog describe_node lists the node's parameters",
    "bad_enum": "catalog describe_node lists the allowed values",
    "bad_value": "catalog describe_node shows the parameter's type and values",
    "unknown_port": "inspect explain shows the node's ports",
    "wrong_port": "connect an output port to an input port (inspect explain shows both)",
    "nodes_stacked": "graph auto_layout",
    "bad_path": "pass a terrain name (alpine, alpine_v003) or a full path",
    "path_not_allowed": "pass a full path outside the Gaea install and the gaea-mcp code folder",
    "path_read_only": "the Gaea install and the gaea-mcp code folder are never written: save elsewhere",
    "old_version": "open the file in Gaea and save it: Gaea then writes its own version",
    "file_open_in_gaea": "the MCP wrote a new version: open that one in Gaea (files open_in_gaea)",
    "file_locked": "another program holds the file: close it in Gaea or Explorer and try again",
    "file_exists": "save a new version instead; files promote overwrite=true replaces a project version",
    "file_not_found": "files list and files sandbox_list show what exists",
    "encoding": "the file must be UTF-8: open it in Gaea and save it again",
    "write_failed": "check free disk space and that the folder is writable (gaea doctor)",
    "read_failed": "check that the file exists and is not open in another program",
    # C. graph logic
    "required_input": "connect the input (graph connect); inspect validate names the port",
    "cycle": "remove one wire of the loop (graph disconnect); only LoopBegin/LoopEnd may loop",
    "nothing_to_export": "mark an output: exports mark_node",
    "flat_output": "put an Autolevel after the source (graph insert_between), then build again",
    "duplicate_filename": "give each export its own filename",
    "unknown_node": "catalog list_nodes search=<word> finds the real name",
    "node_unsupported": "this node type has no Gaea-saved template; build that part in Gaea",
    # D. headless builds
    "build_timeout": "build at a lower resolution, or raise GAEA_MCP_BUILD_TIMEOUT_S",
    "job_not_finished": "wait and ask again: jobs status",
    "unknown_variable": "vars list shows the names (case sensitive)",
    "bad_build_path": "keep terrain names short: the build folder path must stay under 200 characters",
    "build_failed": "jobs report names the failing node; check its inputs and parameters, then rebuild",
    "swarm_crashed": "build again once; if it repeats, jobs report shows the last node built: bypass or "
    "replace the next one, and update the graphics driver",
    "too_many_builds": "at most 8 builds per call; the others wait in the queue (jobs queue)",
    "busy": "a build of this terrain is running: jobs status, or jobs cancel",
    "stale_cache": "nothing to do: every MCP build runs with --ignorecache",
    "no_outputs": "mark an output (exports mark_node) and build again; jobs report shows the log",
    "resolution_too_low": "settings set_build resolution=4096, then add the region",
    "bad_resolution": "use 512, 1024, 2048, 4096, 8192 or 16384",
    "confirm_required": "Ask the user in chat; call again with confirm=true only after they say yes.",
    "not_confirmed": "nothing was changed; call again and accept the dialog to go ahead",
    # E. images
    "terraced": "images prepare blur=2 (an 8-bit picture has only 256 heights)",
    "bad_fit": "fit = pad | crop | stretch",
    "inverted": "images prepare invert=true (or create from_heightmap invert=true)",
    "image_not_received": "a picture in the chat does not reach the server: pass image_path (a full "
    "path) or image_base64",
    "missing_file": "pass the full path of the file",
    "image_too_large": "scale the picture down to the build resolution first (images prepare size=4096)",
    "out_of_memory": "use a smaller picture or a lower resolution",
    "bad_image": "use a PNG, TIFF, JPEG or EXR picture; a colour picture is read as brightness",
    "image_unreadable": "use a PNG, TIFF, JPEG or EXR picture",
    "flat_image": "the picture has one value only: pick another picture",
    # F. tokens and behaviour
    "result_too_long": "results are cut at 15 lines: pass detail=true for the full JSON",
    "preview_too_large": "previews are 512 px JPEG; pass size (up to 2048) only when needed",
    "fixed_seed": "pass another seed, or build variations: build variations count=4",
    # general
    "missing_argument": "pass the named argument",
    "bad_arguments": "check the argument names, types and allowed values in the tool's schema",
    "unknown_action": "use one of the actions in the tool's action list",
    "internal": GENERAL_FIX,
    "io_error": "check the path, free disk space and that no other program holds the file",
}

FAMILIES: tuple[tuple[str, str], ...] = (
    ("unknown_", "list the valid names first (catalog, inspect summary, vars list, settings list)"),
    ("duplicate_", "pick a name that is not in use"),
    ("missing_", "pass the missing argument"),
    ("bad_", "check the value against the tool's argument description"),
    ("too_many_", "pass fewer items per call"),
    ("nothing_to_", "nothing to do: check the file with inspect summary"),
    ("not_", "check the item with files sandbox_list or inspect summary"),
    ("no_", "inspect summary shows what the terrain has"),
)

# The error table of the design, row by row -> the code that names it.
PLAN_ROWS: dict[str, str] = {
    "A1": "uv_not_found",
    "A2": "stdout_polluted",
    "A3": "gaea_not_found",
    "A4": "wrong_interpreter",
    "A5": "server_start_failed",
    "A6": "duplicate_server",
    "B1": "bad_json",
    "B2": "dangling_ref",
    "B3": "unknown_param",
    "B4": "bad_enum",
    "B5": "unknown_port",
    "B6": "nodes_stacked",
    "B7": "bad_path",
    "B8": "old_version",
    "B9": "file_open_in_gaea",
    "B10": "encoding",
    "B11": "bad_value",
    "C1": "required_input",
    "C2": "cycle",
    "C3": "nothing_to_export",
    "C4": "flat_output",
    "C5": "duplicate_filename",
    "C6": "unknown_node",
    "D1": "build_timeout",
    "D2": "job_not_finished",
    "D3": "unknown_variable",
    "D4": "bad_build_path",
    "D5": "build_failed",
    "D6": "swarm_crashed",
    "D7": "too_many_builds",
    "D8": "stale_cache",
    "D9": "no_outputs",
    "D10": "resolution_too_low",
    "E1": "terraced",
    "E2": "bad_fit",
    "E3": "inverted",
    "E4": "image_not_received",
    "E5": "missing_file",
    "E6": "image_too_large",
    "E7": "bad_image",
    "F1": "result_too_long",
    "F2": "unknown_param",
    "F3": "preview_too_large",
    "F4": "fixed_seed",
}


def fix_for(code: str) -> str:
    """The default fix of a code: its own, its family's, or the general one."""
    if code in FIXES:
        return FIXES[code]
    return next((fix for prefix, fix in FAMILIES if code.startswith(prefix)), GENERAL_FIX)


def failure(code: str, message: str, fix: str = "") -> dict[str, Any]:
    return {"ok": False, "code": code, "message": message, "fix": fix or fix_for(code)}


def failure_line(code: str, message: str, fix: str = "") -> str:
    """``{"ok":false,"code":…,"message":…,"fix":…}`` on one line."""
    return json.dumps(failure(code, message, fix), ensure_ascii=False, separators=(",", ":"))


class GaeaError(Exception):
    """An error the model can act on."""

    def __init__(self, code: str, message: str, fix: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.fix = fix or fix_for(code)

    def as_dict(self) -> dict[str, Any]:
        return failure(self.code, self.message, self.fix)

    def line(self) -> str:
        return failure_line(self.code, self.message, self.fix)


def _short(exc: BaseException, limit: int = 300) -> str:
    text = " ".join(str(exc).split()) or type(exc).__name__
    return text if len(text) <= limit else text[: limit - 1] + "…"


def failure_of(exc: BaseException) -> GaeaError:
    """Any exception as a ``GaeaError``; one that is not expected becomes ``internal``."""
    if isinstance(exc, GaeaError):
        return exc
    from pydantic import ValidationError

    if isinstance(exc, ValidationError):
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first.get("loc", ())) or "arguments"
        more = f" (+{exc.error_count() - 1} more)" if exc.error_count() > 1 else ""
        return GaeaError("bad_arguments", f"{where}: {first.get('msg', 'invalid')}{more}")
    if isinstance(exc, FileNotFoundError):
        return GaeaError("file_not_found", _short(exc))
    if isinstance(exc, PermissionError):
        return GaeaError("file_locked", _short(exc))
    if isinstance(exc, MemoryError):
        return GaeaError("out_of_memory", "not enough memory for this picture or build")
    if isinstance(exc, subprocess.TimeoutExpired):
        return GaeaError("build_timeout", f"stopped after {exc.timeout:g} s")
    if isinstance(exc, UnicodeError):
        return GaeaError("encoding", _short(exc))
    if isinstance(exc, OSError):
        return GaeaError("io_error", _short(exc))
    return GaeaError("internal", f"{type(exc).__name__}: {_short(exc, 200)}")
