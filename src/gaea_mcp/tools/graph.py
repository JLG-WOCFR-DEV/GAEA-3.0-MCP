"""Tool ``graph``: edit a terrain's node graph. Every edit is validated and saved as a new version.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

The source file is never changed: an edit reads it, changes the copy in memory (core/graph), checks it
(core/validator) and writes ``<name>_vNNN.terrain`` into today's sandbox folder. ``undo`` and ``redo``
write nothing: they answer with the earlier or later version to continue from.

The feature actions (bypass … insert_chokepoint) write only shapes Gaea itself saved
(core/features, one capture each).
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from ..config import get_config
from ..core import bake, gates, mixer, views
from ..core import features as ft
from ..core import graph as g
from ..core import graph_ops as ops
from ..core.errors import GaeaError
from ..core.sandbox import children_of, parent_of, resolve_terrain, split_version
from ..core.serializer import f32
from ..core.skeleton import asset, nodes
from ..core.templates import get_templates
from ..strict import make_strict
from . import macros
from .common import guard, need, open_terrain, reply, save

GraphAction = Literal[
    "add_node",
    "remove_node",
    "duplicate_node",
    "replace_node",
    "connect",
    "disconnect",
    "insert_between",
    "set_param",
    "auto_layout",
    "list_tabs",
    "add_tab",
    "rename_tab",
    "move_to_tab",
    "rename_group",
    "ungroup",
    "set_position",
    "lock_preview",
    "set_underlay",
    "ignore_underlay",
    "copy_properties",
    "save_macro",
    "insert_macro",
    "undo",
    "redo",
    "bypass",
    "unbake",
    "rename",
    "set_shape",
    "bookmark",
    "add_portal",
    "group",
    "add_note",
    "add_modifier",
    "reorder_modifiers",
    "set_expression",
    "insert_chokepoint",
    "combine_colors",
    "insert_lookdev_gates",
]
ACTIONS = " | ".join(GraphAction.__args__)  # type: ignore[attr-defined]
NOTE_GAP = 260.0  # a note without a position is put this far above the node or the graph


def _modifier_value(value: Any) -> Any:
    """Numbers as Gaea writes them: ``[x, y]`` becomes ``{X, Y}`` without the zeros."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, list | tuple) and len(value) == 2:
        return {k: float(v) for k, v in zip("XY", value, strict=True) if v}
    if isinstance(value, dict):
        return {k: float(v) for k, v in value.items() if v}
    return value


def feature(
    doc: dict[str, Any],
    action: str,
    node: int | str | None,
    to: int | str | None,
    type: str | None,  # noqa: A002
    params: dict[str, Any] | None,
    name: str | None,
    from_port: str | None,
    to_port: str | None,
    on: bool,
    shape: str | None,
    members: list[int | str] | None,
    text: str | None,
    order: list[int] | None,
    position: list[float] | None,
) -> str:
    """One feature action on ``doc``; returns the line that says what was done."""
    templates = get_templates()
    if action == "group":
        ids = [g.find_node(doc, ref)["Id"] for ref in need(members, "nodes", action)]
        group_id = ft.add_group(doc, need(name, "name", action), ids)
        return f"grouped {len(ids)} nodes as {name!r} (group {group_id})"
    if action == "add_note":
        words = need(text, "text", action)
        if position is None:
            spots = [n["Position"] for n in nodes(doc).values()]
            if node is not None:
                spots = [g.find_node(doc, node)["Position"]]
            left = min((p.get("X", 0.0) for p in spots), default=g.ORIGIN[0])
            top = min((p.get("Y", 0.0) for p in spots), default=g.ORIGIN[1])
            position = [f32(left), f32(top - NOTE_GAP)]
        note_id = ft.add_note(doc, words, (position[0], position[1]), name=name or "Note")
        return f"added note {note_id} at {views.show(float(position[0]))}, {views.show(float(position[1]))}"
    target = g.find_node(doc, need(node, "node", action))
    node_id, label = target["Id"], views.label(target)
    if action == "bypass":
        ft.set_bypass(doc, node_id, on, templates)
        return f"{label}: bypassed" if on else f"{label}: bypass off"
    if action == "rename":
        ft.rename_node(doc, node_id, need(name, "name", action))
        return f"renamed {label} to {name!r}"
    if action == "set_shape":
        wanted = need(shape, "shape", action)
        ft.set_node_size(doc, node_id, None if wanted == "Standard" else wanted, templates)
        return f"{label}: shape {wanted}"
    if action == "bookmark":
        marks = asset(doc)["State"]["NodeBookmarks"]["$values"]
        if on:
            ft.add_bookmark(doc, node_id)
        elif node_id in marks:
            marks.remove(node_id)
        return f"{label}: bookmarked" if on else f"{label}: bookmark removed"
    if action == "add_portal":
        consumer = g.find_node(doc, need(to, "to", action))
        out = from_port or g.primary_port(target, "Out")
        into = to_port or g.primary_port(consumer, "In")
        ft.make_portal(doc, node_id, consumer["Id"], out, into)
        return f"portal: {node_id}.{out} publishes, {consumer['Id']}.{into} consumes (the wire stays)"
    if action == "add_modifier":
        kind = need(type, "type", action)
        values = {key: _modifier_value(value) for key, value in (params or {}).items()}
        ft.add_modifier(doc, node_id, kind, values, templates)
        stack = target["Modifiers"]["$values"]
        return f"{label}: modifier {stack[-1]['Name']} added at position {len(stack) - 1}"
    if action == "reorder_modifiers":
        ft.order_modifiers(doc, node_id, need(order, "order", action))
        names = ", ".join(str(m.get("Name")) for m in target["Modifiers"]["$values"])
        return f"{label}: modifiers now {names}"
    if action == "set_expression":
        wanted = need(params, "params", action)
        table = asset(doc)["Automation"]["Expressions"]
        template = g.lookup_template(templates, g.node_kind(target))
        done = []
        for key, words in wanted.items():
            if words is None or str(words).strip() == "":
                real = template.key(key) or key
                if table.pop(f"{node_id}_{real}", None) is None:
                    raise GaeaError("no_expression", f"{label}.{real} has no expression", "use vars list")
                done.append(f"{real}: removed")
                continue
            words = str(words)
            # Gaea's expression editor stores the text with a closing line break (capture 05)
            ft.set_expression(doc, node_id, key, words if words.endswith("\n") else words + "\r\n", templates)
            done.append(f"{template.key(key)} = {words.strip()}")
        return f"{label}: expression " + "; ".join(done)
    # insert_chokepoint
    out = from_port or g.primary_port(target, "Out")
    port = g.find_port(target, out, "Out")
    primary = out == g.primary_port(target, "Out")
    users = sum(
        1 for _, _, source, source_port, _ in _wires(doc) if source == node_id and source_port == port["Name"]
    )
    # captured: a chokepoint on Erosion2.Flow has render intent Mask (14b); on the primary output none (14)
    new_id = ft.add_chokepoint(
        doc, node_id, port["Name"], render_intent=None if primary else "Mask", templates=templates
    )
    note = (
        f"; {users} wires still come from {node_id}.{port['Name']} (move them with connect)" if users else ""
    )
    return f"added chokepoint {new_id} on {node_id}.{port['Name']}" + note


def _wires(doc: dict[str, Any]) -> list[tuple[int, str, int, str, Any]]:
    """(consumer id, input port, source id, source port, record) for every wire."""
    found = []
    for node in nodes(doc).values():
        for port in node["Ports"]["$values"]:
            record = port.get("Record")
            if record:
                found.append((node["Id"], port["Name"], record["From"], record["FromPort"], record))
    return found


def _template(doc: dict[str, Any], node: dict[str, Any]) -> Any:
    return g.lookup_template(get_templates(), g.node_kind(node))


def edit_graph(
    action: str,
    file: str,
    node: int | str | None = None,
    to: int | str | None = None,
    type: str | None = None,  # noqa: A002 - the argument name the model sees
    params: dict[str, Any] | None = None,
    name: str | None = None,
    from_port: str | None = None,
    to_port: str | None = None,
    save_to: str | None = None,
    on: bool = True,
    shape: str | None = None,
    members: list[int | str] | None = None,
    text: str | None = None,
    order: list[int] | None = None,
    position: list[float] | None = None,
) -> str:
    cfg = get_config()
    if action in ("undo", "redo"):
        path = resolve_terrain(file, cfg)
        if action == "undo":
            found = parent_of(path)
            if found is None:
                raise GaeaError(
                    "nothing_to_undo", f"{path.name} has no earlier version on record", "use files versions"
                )
        else:
            later = children_of(path, cfg)
            if not later:
                raise GaeaError("nothing_to_redo", f"No version was made from {path.name}", "nothing to do")
            found = later[-1]
        return reply([f"{action}: continue from {found}", f"{path.name} is kept; nothing was changed"])

    path, doc = open_terrain(file, cfg)
    templates = get_templates()
    warnings: list[str] = []
    done: str

    if action == "list_tabs":
        return reply(ops.tab_lines(doc))
    if action == "save_macro":
        saved = macros.capture(doc, need(name, "name", action), need(members, "nodes", action), from_port)
        return reply([f"saved graph macro: {saved}"])
    if action == "insert_macro":
        done = macros.insert(doc, need(name, "name", action), node, to, from_port, to_port, warnings)
    elif action in ("add_tab", "rename_tab"):
        done = ops.name_tab(
            doc, need(name, "name", action), need(node, "node", action) if action == "rename_tab" else None
        )
    elif action == "move_to_tab":
        refs = members if members is not None else [need(node, "node", action)]
        done = ops.move_to_tab(doc, refs, need(name, "name", action))
    elif action in ("ungroup", "rename_group"):
        group = str(need(node, "node", action))
        groups = asset(doc)["Terrain"]["Groups"]
        if group not in groups:
            raise GaeaError("unknown_group", f"No group with id {group}")
        if action == "ungroup":
            del groups[group]
            done = f"removed group {group}, kept its nodes"
        else:
            ft.edit_group(doc, int(group), name=need(name, "name", action))
            done = f"renamed group {group} to {name!r}"
    elif action == "set_position":
        done = ops.position_node(
            g.find_node(doc, need(node, "node", action)), need(position, "position", action)
        )
    elif action == "copy_properties":
        done = ops.copy_properties(
            g.find_node(doc, need(node, "node", action)), g.find_node(doc, need(to, "to", action))
        )
    elif action in ("lock_preview", "set_underlay", "ignore_underlay"):
        ident = g.find_node(doc, need(node, "node", action))["Id"]
        if action == "ignore_underlay":
            ft._set_tail(doc, ident, "IgnoreUnderlay", True if on else None, templates)
            done = f"{ident} IgnoreUnderlay {on}"
        else:
            done = ops.preview(doc, ident, action, on)
    elif action == "unbake":
        target = g.find_node(doc, need(node, "node", action))
        done = bake.unbake_node(doc, target)
    elif action == "add_node":
        template = g.lookup_template(templates, need(type, "type", action))
        new, warnings = g.create_node(doc, template, params, name=name)
        done = f"added {views.label(new)}"
        if node is not None:
            source = g.find_node(doc, node)
            spot = source["Position"]
            new["Position"] = {"X": g.f32(spot.get("X", 0.0) + g.X_STEP), "Y": spot.get("Y", g.ORIGIN[1])}
            out = from_port or g.primary_port(source, "Out")
            g.connect(doc, source["Id"], new["Id"], out, to_port or g.primary_port(new, "In"))
            done += f" <- {source['Id']}.{out}"
    elif action == "remove_node":
        target = g.find_node(doc, need(node, "node", action))
        wires = g.remove_node(doc, target["Id"])
        done = f"removed {views.label(target)} and {wires} wires"
    elif action == "duplicate_node":
        target = g.find_node(doc, need(node, "node", action))
        new = g.duplicate_node(doc, target["Id"])
        if name:
            new["Name"] = name
        done = f"duplicated {views.label(target)} as {views.label(new)} (same inputs, no export mark)"
    elif action == "replace_node":
        target = g.find_node(doc, need(node, "node", action))
        template = g.lookup_template(templates, need(type, "type", action))
        old = views.label(target)
        new, warnings = g.replace_node(doc, target["Id"], template, params)
        done = f"replaced {old} with {views.label(new)}"
    elif action == "connect":
        source = g.find_node(doc, need(node, "node", action))
        target = g.find_node(doc, need(to, "to", action))
        out = from_port or g.primary_port(source, "Out")
        into = to_port or g.primary_port(target, "In")
        g.connect(doc, source["Id"], target["Id"], out, into)
        done = f"connected {source['Id']}.{out} -> {target['Id']}.{into}"
    elif action == "disconnect":
        target = g.find_node(doc, need(node, "node", action))
        into = to_port or g.primary_port(target, "In")
        source_id, out = g.disconnect(doc, target["Id"], into)
        done = f"disconnected {source_id}.{out} -> {target['Id']}.{into}"
    elif action == "insert_between":
        source = g.find_node(doc, need(node, "node", action))
        target = g.find_node(doc, need(to, "to", action))
        template = g.lookup_template(templates, need(type, "type", action))
        new, warnings = g.insert_between(doc, source["Id"], target["Id"], template, params, to_port, name)
        done = f"inserted {views.label(new)} between {source['Id']} and {target['Id']}"
    elif action == "set_param":
        target = g.find_node(doc, need(node, "node", action))
        template = _template(doc, target)
        values = need(params, "params", action)
        before = dict(views.node_params(target))
        g.check_params(template, values)  # every name is checked before anything is changed
        warnings = g.set_params(target, template, values)
        after = views.node_params(target)
        changed = [f"{k}={views.show(v)}" for k, v in after.items() if before.get(k) != v or k not in before]
        done = f"{views.label(target)}: " + (", ".join(changed) or "no change")
    elif action == "auto_layout":
        done = f"laid out {g.auto_layout(doc)} nodes"
    elif action == "combine_colors":
        if not isinstance(params, dict) or not isinstance(params.get("layers"), list):
            raise GaeaError(
                "bad_mixer_layers",
                "combine_colors requires params={'layers': [...]}",
                "pass params={'layers': [{'layer_id': '...', 'mask_id': '...', 'blending': 1.0}]}",
            )
        created, warnings = mixer.apply_combine_color_chain(
            doc,
            templates,
            need(node, "node", action),
            params["layers"],
            name_prefix=name or "ColorBlend",
            to_ref=to,
            to_port=to_port,
        )
        labels = ", ".join(views.label(n) for n in created)
        done = f"chained {len(created)} Combine node(s): {labels}"
        if to is not None:
            consumer = g.find_node(doc, to)
            into = to_port or g.primary_port(consumer, "In")
            done += f" -> {consumer['Id']}.{into}"
    elif action == "insert_lookdev_gates":
        gate_lines, gate_warnings = gates.insert_lookdev_gates(doc, templates)
        warnings.extend(gate_warnings)
        done = "; ".join(gate_lines)
        warnings.append(
            "next: open in Gaea 3, bake ErosionGate once, save, then rebuild with use_cache=true"
        )
    else:
        done = feature(
            doc,
            action,
            node,
            to,
            type,
            params,
            name,
            from_port,
            to_port,
            on,
            shape,
            members,
            text,
            order,
            position,
        )

    base = split_version(path.stem)[0]
    out_path, notes = save(doc, base, f"graph.{action}", path, save_to, warnings, cfg)
    return reply([f"saved: {out_path}", done, f"{len(nodes(doc))} nodes, {len(g.edges(doc))} wires", *notes])


def register(mcp: MCPServer) -> None:
    """Register the ``graph`` tool on ``mcp``."""

    @mcp.tool(name="graph", structured_output=False)
    def graph(
        action: Annotated[
            GraphAction,
            Field(description=ACTIONS),
        ],
        file: Annotated[
            str, Field(max_length=260, description="terrain name (alpine or alpine_v003) or path")
        ],
        node: Annotated[
            int | str | None,
            Field(description="node, old tab name/index, group id or insert_macro source"),
        ] = None,
        to: Annotated[
            int | str | None, Field(description="consumer or copy_properties target of same type")
        ] = None,
        type: Annotated[  # noqa: A002
            str | None,
            Field(
                max_length=60,
                description="add_node / replace_node / insert_between: node type; add_modifier: modifier",
            ),
        ] = None,
        params: Annotated[
            dict[str, Any] | None,
            Field(
                description=(
                    "parameters, GUI name or JSON key -> value; set_expression: -> expression text; "
                    'combine_colors: {"layers": [...]}'
                )
            ),
        ] = None,
        name: Annotated[
            str | None,
            Field(max_length=80, description="new name, destination tab or workspace graph macro name"),
        ] = None,
        from_port: Annotated[str | None, Field(max_length=40, description="default: primary output")] = None,
        to_port: Annotated[str | None, Field(max_length=40, description="default: primary input")] = None,
        save_to: Annotated[
            str | None,
            Field(
                max_length=200,
                description="project or full folder; default: sandbox, or next to an outside file",
            ),
        ] = None,
        on: Annotated[
            bool, Field(description="false disables bypass, bookmark, lock_preview or underlay")
        ] = True,
        shape: Annotated[
            Literal["Standard", "Small", "Compact"] | None, Field(description="set_shape: node shape")
        ] = None,
        nodes: Annotated[  # noqa: F811 - the argument name the model sees
            list[int | str] | None,
            Field(
                max_length=200,
                description="group, move_to_tab, save_macro (single output): node ids or names",
            ),
        ] = None,
        text: Annotated[str | None, Field(max_length=4000, description="add_note: the text")] = None,
        order: Annotated[
            list[int] | None,
            Field(max_length=40, description="reorder_modifiers: current positions in their new order"),
        ] = None,
        position: Annotated[
            list[float] | None,
            Field(min_length=2, max_length=2, description="add_note or set_position [x, y]"),
        ] = None,
    ) -> str:
        """Versioned graph edits. save_macro stores nodes. insert_macro expands them with fresh IDs."""
        members = nodes
        return guard(
            "graph",
            action,
            lambda: edit_graph(
                action,
                file,
                node,
                to,
                type,
                params,
                name,
                from_port,
                to_port,
                save_to,
                on,
                shape,
                members,
                text,
                order,
                position,
            ),
        )

    make_strict(mcp, "graph")
