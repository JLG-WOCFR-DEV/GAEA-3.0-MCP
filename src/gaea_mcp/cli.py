"""The ``gaea-mcp`` command: the stdio MCP server by default, ``--version`` and ``doctor``.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

The server never writes to stdout (it carries MCP traffic only). ``--version``, ``--help`` and ``doctor``
are one-shot commands for a person at a terminal and answer there.
"""

from __future__ import annotations

import sys

from . import __version__

USAGE = """gaea-mcp {version}: MCP server for QuadSpinner Gaea 3 (and Gaea 2)

  gaea-mcp             run the MCP server over stdio (what an MCP client starts)
  gaea-mcp doctor      check the Gaea install, the data folder and the first-run setup
  gaea-mcp --version   print the version

Settings: GAEA_PATH (the folder with Gaea.Swarm.exe), GAEA_MCP_HOME (the data folder).
"""


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("--version", "-V", "version"):
        sys.stdout.write(f"gaea-mcp {__version__}\n")
        return 0
    if args and args[0] in ("--help", "-h", "help"):
        sys.stdout.write(USAGE.format(version=__version__))
        return 0
    if sys.platform != "win32":
        sys.stderr.write(
            "gaea-mcp runs on Windows only: QuadSpinner Gaea is a Windows program "
            f"(this is {sys.platform}).\n"
        )
        return 1
    if args and args[0] not in ("doctor", "serve"):
        sys.stderr.write(f"gaea-mcp: unknown argument {args[0]!r}\n\n" + USAGE.format(version=__version__))
        return 2
    from . import server  # imported late: it sets up logging and the data folders

    if args and args[0] == "doctor":
        lines = server.doctor_lines()
        sys.stdout.write("\n".join(lines) + "\n")
        return 0 if not lines[0].startswith("doctor: FAIL") else 1
    server.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
