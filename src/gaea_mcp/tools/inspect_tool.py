"""Tool ``inspect``: read a terrain file without changing it.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>
"""

from __future__ import annotations

from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from ..core import bake, views
from ..core.graph import find_node
from ..core.housekeeping import show_size
from ..core.skeleton import nodes
from ..core.validator import validate
from ..strict import make_strict
from .common import MAX_LINES, guard, need, open_terrain, reply, to_json

InspectAction = Literal[
    "summary", "explain", "find_nodes", "trace_up", "trace_down", "diff", "validate", "bake_state"
]


def _node_rows(doc: dict, found: list[dict], head: str) -> list[str]:
    rows = [views.node_line(doc, node) for node in found[: MAX_LINES - 2]]
    rest = found[MAX_LINES - 2 :]
    more = [f"+{len(rest)} more: " + ", ".join(views.label(n) for n in rest)[:300]] if rest else []
    return [head, *rows, *more]


def inspect_terrain(
    action: str,
    file: str,
    node: int | str | None = None,
    other: str | None = None,
    search: str | None = None,
    detail: bool = False,
) -> str:
    path, doc = open_terrain(file)
    if action == "summary":
        info = views.summary(doc)
        if detail:
            return to_json({"file": str(path), **info})
        types = ", ".join(f"{k}×{v}" if v > 1 else k for k, v in info["types"].items())
        marks = [
            f"{m['node']} {m['filename']}.{m['format']}"
            + (f" [{'+'.join(m['ports'])}]" if len(m["ports"]) != 1 else "")
            + ("" if m["enabled"] else " (off)")
            for m in info["exports"]
        ]
        lines = [
            f"file: {path}",
            f"{info['nodes']} nodes, {info['wires']} wires, resolution {info['resolution']}, "
            f"Gaea {info['gaea_version']}",
            ("types: " + types)[:400],
            "exports: " + ("; ".join(marks)[:400] if marks else "none"),
        ]
        for key in ("variables", "groups", "regions", "profiles"):
            if info[key]:
                lines.append(f"{key}: " + ", ".join(str(v) for v in info[key])[:200])
        if info["notes"]:
            lines.append(f"notes: {info['notes']}")
        return reply(lines)
    if action == "explain":
        table = nodes(doc)
        found = [table[str(n)] for n in views.flow_order(doc)]
        if detail:
            return to_json(
                [
                    {
                        "id": n["Id"],
                        "type": views.node_kind(n),
                        "name": n.get("Name"),
                        "params": views.node_params(n),
                        "inputs": {
                            p["Name"]: f"{p['Record']['From']}.{p['Record']['FromPort']}"
                            for p in n["Ports"]["$values"]
                            if "Record" in p
                        },
                    }
                    for n in found
                ]
            )
        return reply(
            _node_rows(doc, found, f"{len(found)} nodes in flow order (id type <- source | params):")
        )
    if action == "find_nodes":
        found = views.find(doc, search)
        if detail:
            return to_json(
                [{"id": n["Id"], "type": views.node_kind(n), "name": n.get("Name")} for n in found]
            )
        return reply(_node_rows(doc, found, f"{len(found)} of {len(nodes(doc))} nodes match {search!r}:"))
    if action in ("trace_up", "trace_down"):
        start = find_node(doc, need(node, "node", action))
        found = views.trace(doc, start["Id"], up=action == "trace_up")
        if detail:
            return to_json(
                [{"id": n["Id"], "type": views.node_kind(n), "name": n.get("Name")} for n in found]
            )
        side = "upstream of" if action == "trace_up" else "downstream of"
        return reply(
            _node_rows(doc, found, f"{len(found)} nodes {side} {views.label(start)}, nearest first:")
        )
    if action == "diff":
        second, doc_b = open_terrain(need(other, "other", action))
        lines = views.graph_diff(doc, doc_b)
        if detail:
            return to_json({"from": str(path), "to": str(second), "changes": lines})
        head = f"{len(lines)} changes from {path.name} to {second.name}:"
        return reply([head, *lines] if lines else [f"no graph changes from {path.name} to {second.name}"])
    if action == "bake_state":
        info = bake.read_bake_state(doc, path)
        if detail:
            return to_json({"file": str(path), **info})
        sizing = info["build_sizing"]
        st = info["state_resolutions"]
        rt = info["runtime_cache"]
        gcache = info["cache_inventory"]["gaea_global_cache"]
        lines = [
            f"bake_state: {path.name} (Gaea {info['gaea_major']})",
            f"sizing: resolution={sizing['resolution']} px, bake={sizing['bake_resolution']} px, "
            f"bucket={sizing['bucket_resolution']} px",
            f"state: bake={st['bake_resolution']} px, preview={st['preview_resolution']} px, "
            f"hd={st['hd_resolution']} px",
            f"runtime: preserve_tiled_cache={rt['preserve_tiled_cache']}, "
            f"persist_on_save={rt['persist_on_save']}",
            f"baked nodes: {len(info['baked_nodes'])}, overridden/locked: {len(info['overridden_nodes'])}",
            f"gaea global cache (read-only): {gcache['files']} files ({show_size(gcache['bytes'])})",
        ]
        for bnode in info["baked_nodes"][:4]:
            lines.append(f"baked: {bnode['id']} {bnode['name']} ({bnode['type']})")
        for local in info["cache_inventory"]["local_caches"][:3]:
            lines.append(
                f"local cache: {local['path']} ({local['files']} files, {show_size(local['bytes'])})"
            )
        lines.append(f"note: {info['swarm_note']}")
        return reply(lines)
    issues = validate(doc)
    errors = sum(1 for i in issues if i.level == "error")
    if detail:
        return to_json(
            [{"level": i.level, "code": i.code, "message": i.message, "fix": i.fix} for i in issues]
        )
    head = f"{path.name}: {errors} errors, {len(issues) - errors} warnings"
    return reply([head, *(i.line() for i in issues)])


def register(mcp: MCPServer) -> None:
    """Register the ``inspect`` tool on ``mcp``."""

    @mcp.tool(name="inspect", structured_output=False)
    def inspect(
        action: Annotated[
            InspectAction,
            Field(
                description="summary | explain | find_nodes | trace_up | "
                "trace_down | diff | validate | bake_state"
            ),
        ],
        file: Annotated[
            str, Field(max_length=260, description="terrain name (alpine or alpine_v003) or path")
        ],
        node: Annotated[int | str | None, Field(description="trace_up / trace_down: node id or name")] = None,
        other: Annotated[str | None, Field(max_length=260, description="diff: the second terrain")] = None,
        search: Annotated[str | None, Field(max_length=80, description="find_nodes: type or name")] = None,
        detail: Annotated[bool, Field(description="JSON result")] = False,
    ) -> str:
        """Read a terrain: summary, explain (flow order), find/trace nodes, diff two files, validate."""
        return guard("inspect", action, lambda: inspect_terrain(action, file, node, other, search, detail))

    make_strict(mcp, "inspect")
