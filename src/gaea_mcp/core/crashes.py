"""Crashes of the Gaea window (not of Swarm): the reports it wrote and the Diagnostics windows left open.

Read only: nothing is closed or deleted.
"""

from __future__ import annotations

import time
from pathlib import Path

import psutil

from ..config import Config

RECENT_DAYS = 7
CAUSES = (  # text of CRASH_Error_*.txt -> what it means
    (
        "Failed to make context current",
        "the 3D view lost the graphics card, which happens when the PC goes to sleep with Gaea open: "
        "close Gaea before leaving the PC, or raise the sleep delay",
    ),
)


def diagnostics_windows() -> int:
    """How many ``Diagnostics.exe --crash`` processes are still open."""
    count = 0
    for proc in psutil.process_iter(["name", "cmdline"]):
        name, args = proc.info["name"] or "", proc.info["cmdline"] or []
        count += name.lower() == "diagnostics.exe" and "--crash" in args
    return count


def last_crash(cfg: Config, now: float | None = None) -> tuple[Path, float] | None:
    """The newest crash report of the Gaea window from the last ``RECENT_DAYS`` days, and its time."""
    since = (now or time.time()) - RECENT_DAYS * 86400
    found: list[tuple[float, Path]] = []
    try:
        for path in (cfg.gaea_path / "Data" / "Logs").glob("CRASH_Error_*.txt"):
            if (when := path.stat().st_mtime) >= since:
                found.append((when, path))
    except OSError:
        return None
    if not found:
        return None
    when, path = max(found)
    return path, when


def crash_lines(cfg: Config) -> list[str]:
    """Doctor lines: empty when the Gaea window has not crashed lately."""
    lines: list[str] = []
    if found := last_crash(cfg):
        path, when = found
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            text = ""
        cause = next((why for mark, why in CAUSES if mark in text), "")
        first = text.strip().splitlines()[0][:160] if text.strip() else "empty report"
        lines.append(
            f"[WARN] the Gaea window crashed on {time.strftime('%Y-%m-%d %H:%M', time.localtime(when))} "
            f"(builds do not use this window): {cause or first} | {path}"
        )
    if windows := diagnostics_windows():
        lines.append(
            f"[WARN] {windows} Gaea Diagnostics window(s) still open; they hold memory and can be closed"
        )
    return lines
