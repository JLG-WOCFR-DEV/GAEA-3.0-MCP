"""Strict tool input schemas: unknown arguments are rejected and the schema says so.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

mcp 2.3.0 builds each tool's argument model without ``extra="forbid"``, so extra keys are
silently dropped and the published schema has no ``additionalProperties: false``. This
closes both gaps right after a tool is registered.

It also closes the last way an exception could reach the client: arguments that do not fit
the schema, or a crash outside the tool body, come back as ``{ok:false, code, message, fix}`` like
every other failure. Protocol errors (``MCPError``) still pass.
"""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .core.errors import GaeaError


def make_strict(server: MCPServer, tool_name: str) -> None:
    """Forbid unknown arguments for ``tool_name`` and publish that in its input schema."""
    tool = server._tool_manager.get_tool(tool_name)  # noqa: SLF001 - no public accessor in mcp 2.3.0
    if tool is None:
        raise KeyError(f"Tool not registered: {tool_name}")
    model = tool.fn_metadata.arg_model
    model.model_config["extra"] = "forbid"
    model.model_rebuild(force=True)
    tool.parameters["additionalProperties"] = False
    object.__setattr__(tool, "run", _safe_run(tool))


def _safe_run(tool: Any) -> Any:
    plain = tool.run

    async def run(arguments: dict[str, Any], context: Any, convert_result: bool = False) -> Any:
        from .tools.common import failed

        try:
            return await plain(arguments, context, convert_result)
        except ToolError as exc:
            cause = exc.__cause__ or exc
            if isinstance(cause, ToolError):  # raised on purpose by the SDK (a resolver): keep its text
                cause = GaeaError("bad_arguments", str(cause)[:300])
            text = failed(tool.name, str(arguments.get("action", "?")), cause)
            return tool.fn_metadata.convert_result(text) if convert_result else text

    return run
