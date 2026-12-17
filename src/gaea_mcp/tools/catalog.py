"""Tool ``catalog`` and resources ``gaea://node/{name}``, ``gaea://example/{name}``.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

Text results stay within 15 lines; ``detail=true`` returns compact JSON instead.
"""

from __future__ import annotations

import json
import logging
from typing import Annotated, Any, Literal
from urllib.parse import unquote

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from ..config import get_config
from ..core.catalog import MODIFIERS, Catalog, Example, Node, get_catalog, norm
from ..core.errors import GaeaError
from ..core.g3compat import UNAVAILABLE
from ..core.recipes import get_preset, load_presets
from ..core.templates import NodeTemplate, Templates, get_templates
from ..strict import make_strict
from .common import failed, require_gaea

log = logging.getLogger("gaea_mcp.tools.catalog")

CatalogAction = Literal["list_nodes", "describe_node", "search_examples", "list_presets", "list_modifiers"]

MAX_LINES = 15
ROWS = MAX_LINES - 2  # header + "more" line
WIDTH = 170


def _json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _clip(text: str, width: int) -> str:
    return text if len(text) <= width else text[: width - 1].rstrip() + "…"


def _wrap(items: list[str], max_lines: int, width: int = WIDTH, sep: str = ", ") -> list[str]:
    """Join items into at most ``max_lines`` lines; widen the lines when they would not fit."""
    total = sum(len(i) + len(sep) for i in items)
    width = max(width, -(-total // max_lines) + max((len(i) for i in items), default=0))
    lines: list[str] = []
    current = ""
    for item in items:
        candidate = f"{current}{sep}{item}" if current else item
        if current and len(candidate) > width:
            lines.append(current)
            current = item
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def _list_nodes(cat: Catalog, search: str | None, limit: int | None) -> list[str]:
    found = cat.search_nodes(search)
    if not found:
        return [f"0 of {len(cat.nodes)} nodes match {search!r}. Try a shorter word."]
    if not search:
        shown = found[:limit] if limit else found
        head = f"{len(shown)} of {len(cat.nodes)} nodes (describe_node for parameters):"
        return [head, *_wrap([n.name for n in shown], MAX_LINES - 1)]
    rows = found[: min(limit or ROWS, ROWS)]
    out = [f"{len(found)} of {len(cat.nodes)} nodes match:"]
    out += [f"{n.name}: {_clip(n.description, 120)}" for n in rows]
    rest = found[len(rows) :]
    if rest:
        out.append(_clip(f"+{len(rest)} more: " + ", ".join(n.name for n in rest), 400))
    return out


def _template(node: Node, templates: Templates | None = None) -> NodeTemplate | None:
    try:
        return (templates or get_templates()).resolve(node.name)
    except GaeaError:
        return None


def _node_json(node: Node) -> dict[str, Any]:
    """The node as JSON: GUI parameters plus, when Gaea-saved samples exist, ports and JSON keys."""
    out = node.as_dict()
    template = _template(node)
    out["has_template"] = template is not None
    if template is None:
        if get_config().major >= 3 and node.name in UNAVAILABLE:
            out["note"] = UNAVAILABLE[node.name]
        return out
    out["saved_type"] = template.name
    out["ports"] = [
        {"name": name, "type": kind, "display": template.port_display.get(name, name)}
        for name, kind in template.ports
    ]
    gui_keys = set()
    for param in out["params"]:
        if choices := template.ambiguous.get(norm(param["name"])):
            param["choose_key"] = list(choices)
            param["options"] = {
                key: {k: v for k, v in template.params[key].items() if k in ("range", "type", "enum")}
                for key in choices
            }
            gui_keys.update(choices)
            continue
        key = template.key(param["name"])
        if key:
            param["key"] = key
            gui_keys.add(key)
            facts = template.params[key]
            if "range" in facts or "enum" in facts:
                param["type"] = facts["type"]
            if "range" in facts:
                param["range"] = facts["range"]
                param["range_kind"] = "slider"
            if "enum" in facts:
                param["enum"] = facts["enum"]
    if template.name == "Mixer":
        from ..core.graph import BLEND_MODES, MIXER_LAYER_TYPES, MIXER_LAYERS

        out["layers"] = {
            "count_max": MIXER_LAYERS,
            "syntax": "Layer1 .. Layer15",
            "fields": MIXER_LAYER_TYPES,
            "blend_modes": BLEND_MODES,
        }
    extra = [k for k in template.param_keys if k not in gui_keys]
    if extra:
        out["keys_without_gui_name"] = extra
    if template.version is not None:
        out["version"] = template.version
    out["note"] = "Keys without schema or sample evidence are unverified. Slider ranges are advisory."
    return out


def _describe_node(node: Node) -> list[str]:
    lines = [
        (f"[{group}] " if group else "") + ", ".join(p.short() for p in params)
        for group, params in node.groups()
    ]
    while len(lines) > MAX_LINES - 2:  # fold the two shortest neighbours until it fits
        i = min(range(len(lines) - 1), key=lambda k: len(lines[k]) + len(lines[k + 1]))
        lines[i : i + 2] = [f"{lines[i]} ; {lines[i + 1]}"]
    head = f"{node.name}: {_clip(node.description, 200)}"
    template = _template(node)
    if template is None:
        tail = f"{len(node.params)} params. No template. detail=true: JSON."
        if get_config().major >= 3:
            tail = UNAVAILABLE.get(node.name, tail)
    else:
        if template.name != node.name:
            head += f" Saved as {template.name}."
        ports = ", ".join(f"{name} ({kind})" for name, kind in template.ports)
        known = sum(1 for p in node.params if template.key(p.name))
        tail = f"Ports: {ports}. {known} of {len(node.params)} direct keys (detail=true for choices)."
    return [head, *(lines or ["(no parameters)"]), _clip(tail, 400)]


def _example_row(ex: Example) -> str:
    types = ", ".join(f"{t}×{c}" if c > 1 else t for t, c in ex.type_counts()[:8])
    more = len(ex.type_counts()) - 8
    return f"{ex.name} ({len(ex.nodes)} nodes, {ex.resolution}): {types}" + (f", +{more}" if more > 0 else "")


def _search_examples(cat: Catalog, search: str | None, limit: int | None) -> list[str]:
    total = len(cat.examples())
    found = cat.search_examples(search)
    if not found:
        return [f"0 of {total} examples match {search!r}. Search by a word in the name or by node type."]
    if not search:
        shown = found[:limit] if limit else found
        head = f"{len(shown)} of {total} examples (search by name or node type; gaea://example/{{name}}):"
        return [head, *_wrap([e.name for e in shown], MAX_LINES - 1, sep="; ")]
    rows = found[: min(limit or ROWS, ROWS)]
    out = [f"{len(found)} of {total} examples match:", *(_example_row(e) for e in rows)]
    rest = found[len(rows) :]
    if rest:
        out.append(_clip(f"+{len(rest)} more: " + "; ".join(e.name for e in rest), 400))
    return out


def _list_modifiers() -> list[str]:
    try:
        templates: Templates | None = get_templates()
    except GaeaError:
        templates = None
    saved = {norm(name): name for name in (templates.modifiers if templates else {})}
    names = []
    for mod in MODIFIERS:  # a capture decides; failing that, the same name in a Gaea-saved file
        json_type = mod["json_type"] or saved.get(norm(str(mod["gui"])))
        names.append(f"{mod['gui']} = {json_type}" if json_type else f"{mod['gui']} = ?")
    out = [f"{len(MODIFIERS)} GUI modifiers = JSON type (? = not captured yet):", *_wrap(names, 3)]
    if templates:
        out.append(f"{len(saved)} JSON types in Gaea-saved files (use these names):")
        out += _wrap(list(templates.modifiers), 2)
    return out


def _list_presets(name: str | None, detail: bool) -> list[str]:
    """All presets, one line each; with ``name`` one preset and its knobs."""
    presets = load_presets()
    if name:
        preset = get_preset(name)
        if detail:
            data = {"name": preset.name, "about": preset.about, "knobs": preset.knobs, "spec": preset.spec}
            return [_json(data)]
        types = ", ".join(str(n["type"]) for n in preset.spec.get("nodes", ()))
        after = f" (after: {preset.based_on})" if preset.based_on else ""
        knobs = [preset.knob_line(k) for k in preset.knobs]
        knobs = knobs or ["seed (int 1..65535) - same seed = same terrain; without it: the saved terrain"]
        use = f"use: create from_preset preset={preset.name} seed=<n> knobs={{…}}"
        return [
            f"{preset.name}: {preset.about}{after}",
            _clip(f"nodes: {types}", 300),
            *knobs[: MAX_LINES - 3],
            use + '; "<node id>.<Param>" sets one parameter',
        ]
    if detail:
        rows = [
            {"name": p.name, "about": p.about, "knobs": list(p.knobs), "builtin": p.builtin}
            for p in presets.values()
        ]
        return [_json(rows)]
    built = [p for p in presets.values() if p.builtin]
    saved = [p for p in presets.values() if not p.builtin]
    out = [f"{len(presets)} presets (name=<preset> lists its knobs; every preset takes seed):"]
    out += [_clip(p.line(), 200) for p in built[: MAX_LINES - 2]]
    if saved:
        names = ", ".join(p.name for p in saved)
        out.append(_clip(f"{len(saved)} saved (files save_as_preset): {names}", 400))
    return out


def register(mcp: MCPServer) -> None:
    """Register the ``catalog`` tool and the catalog resources on ``mcp``."""

    @mcp.tool(name="catalog", structured_output=False)
    def catalog(
        action: Annotated[
            CatalogAction,
            Field(description="list_nodes | describe_node | search_examples | list_presets | list_modifiers"),
        ],
        name: Annotated[
            str | None, Field(max_length=80, description="describe_node: node name; list_presets: preset")
        ] = None,
        search: Annotated[
            str | None, Field(max_length=80, description="list_nodes / search_examples: text or node type")
        ] = None,
        limit: Annotated[int | None, Field(ge=1, le=200, description="max items")] = None,
        detail: Annotated[bool, Field(description="full JSON instead of the short text")] = False,
    ) -> str:
        """Gaea node catalog: list/search nodes, describe a node's params, examples, presets, modifiers."""
        log.info("catalog action=%s", action)
        try:
            require_gaea()
            cat = get_catalog()
            if action == "list_nodes":
                if detail:
                    found = cat.search_nodes(search)[: limit or 200]
                    templates = get_templates()
                    return _json(
                        [
                            {
                                "name": n.name,
                                "description": n.description,
                                "has_template": _template(n, templates) is not None,
                            }
                            for n in found
                        ]
                    )
                out = _list_nodes(cat, search, limit)
            elif action == "describe_node":
                if not name:
                    raise GaeaError("missing_name", "describe_node needs name", "pass name, e.g. Mountain")
                node = cat.node(name)
                if detail:
                    return _json(_node_json(node))
                out = _describe_node(node)
            elif action == "search_examples":
                if detail:
                    found_ex = cat.search_examples(search)[: limit or 10]
                    return _json([e.as_dict(detail=False) for e in found_ex])
                out = _search_examples(cat, search, limit)
            elif action == "list_presets":
                out = _list_presets(name, detail)
                if detail:
                    return out[0]
            else:
                out = _list_modifiers()
        except Exception as exc:  # noqa: BLE001 - a tool never raises
            return failed("catalog", action, exc)
        return "\n".join(out)

    make_strict(mcp, "catalog")

    @mcp.resource(
        "gaea://node/{name}",
        name="gaea-node",
        description="A Gaea node's parameters, enums and ports (JSON).",
        mime_type="application/json",
    )
    def node_resource(name: str) -> str:
        return _json(_node_json(get_catalog().node(unquote(name))))

    @mcp.resource(
        "gaea://example/{name}",
        name="gaea-example",
        description="Summary of a shipped Gaea example graph (JSON).",
        mime_type="application/json",
    )
    def example_resource(name: str) -> str:
        return _json(get_catalog().example(unquote(name)).as_dict())
