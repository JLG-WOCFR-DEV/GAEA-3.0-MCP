"""Logging for gaea-mcp: rotating file in LOG_DIR plus stderr. Never stdout (MCP traffic only).

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>
"""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler

from .config import Config

LOGGER_NAME = "gaea_mcp"
_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


class SharedRotatingFileHandler(RotatingFileHandler):
    """A rotating log that several gaea-mcp processes can share (Claude Code, Claude Desktop, tests).

    On Windows the rename of a rollover fails while another process has the file open. The rollover is
    then skipped and this process goes on appending, instead of losing every further log line.
    """

    def doRollover(self) -> None:  # noqa: N802 - the base class name
        try:
            super().doRollover()
        except OSError:
            if self.stream is None:
                self.stream = self._open()


def setup_logging(cfg: Config) -> logging.Logger:
    """Attach handlers to the root logger once; safe to call again."""
    root = logging.getLogger()
    root.setLevel(cfg.log_level.upper())
    formatter = logging.Formatter(_FORMAT)

    # Drop anything that would write to stdout.
    for handler in list(root.handlers):
        if getattr(handler, "stream", None) is sys.stdout:
            root.removeHandler(handler)

    if not any(getattr(h, "_gaea_mcp", "") == "stderr" for h in root.handlers):
        stderr_handler = logging.StreamHandler(sys.stderr)
        stderr_handler.setFormatter(formatter)
        stderr_handler._gaea_mcp = "stderr"  # type: ignore[attr-defined]
        root.addHandler(stderr_handler)

    if not any(getattr(h, "_gaea_mcp", "") == "file" for h in root.handlers):
        try:
            cfg.log_dir.mkdir(parents=True, exist_ok=True)
            file_handler = SharedRotatingFileHandler(
                cfg.log_file, maxBytes=1_000_000, backupCount=5, encoding="utf-8"
            )
            file_handler.setFormatter(formatter)
            file_handler._gaea_mcp = "file"  # type: ignore[attr-defined]
            root.addHandler(file_handler)
        except OSError as exc:
            root.warning("File logging disabled (%s): %s", cfg.log_dir, exc)

    return logging.getLogger(LOGGER_NAME)


def tail_log(cfg: Config, lines: int) -> list[str]:
    """Last ``lines`` lines of the MCP log file."""
    try:
        with cfg.log_file.open("r", encoding="utf-8", errors="replace") as fh:
            return [line.rstrip("\n") for line in fh.readlines()[-lines:]]
    except FileNotFoundError:
        return []
