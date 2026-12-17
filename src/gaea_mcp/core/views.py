"""Read-only views of a terrain graph for the ``inspect`` tool: short lines, or data for ``detail``.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from . import formats
from .catalog import build_resolution, norm
from .graph import edges, exports, node_kind, reach
from .serializer import format_float
from .skeleton import asset, nodes

TAIL = {
    "Id",
    "Version",
    "Name",
    "NodeSize",
    "Position",
    "StateOverride",
    "GraphIndex",
    "Directives",
    "CustomColor",
    "OverrideResolution",
    "IgnoreUnderlay",
    "IsLocked",
    "RenderIntentOverride",
    "SaveDefinition",
    "Ports",
    "Modifiers",
    "$type",
}


def show(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return format_float(value)
    if isinstance(value, dict):
        return "(" + ", ".join(show(v) for k, v in value.items() if not k.startswith("$")) + ")"
    return str(value)


def node_params(node: Mapping[str, Any]) -> dict[str, Any]:
    """The node's saved parameters (the keys before ``Id``)."""
    return {k: v for k, v in node.items() if k not in TAIL}


def label(node: Mapping[str, Any]) -> str:
    kind, name = node_kind(node), str(node.get("Name", ""))
    return f"{node['Id']} {kind}" + (f' "{name}"' if name != kind else "")


def flow_order(doc: dict[str, Any]) -> list[int]:
    """Node ids with every source before its consumers (file order otherwise)."""
    table = nodes(doc)
    sources: dict[int, list[int]] = {int(k): [] for k in table}
    for source, _, target, _ in edges(doc):
        if source in sources and target in sources:
            sources[target].append(source)
    done: list[int] = []
    waiting = list(sources)
    while waiting:
        ready = [n for n in waiting if all(s in done or s not in waiting for s in sources[n])]
        ready = ready or waiting[:1]  # a cycle: take the next one anyway
        done += ready
        waiting = [n for n in waiting if n not in ready]
    return done


def node_line(doc: dict[str, Any], node: Mapping[str, Any], width: int = 150) -> str:
    """``732 Erosion2 <- 424.Out | Duration=12, Seed=5 | export EXR | bypassed``."""
    parts = [label(node)]
    wires = [
        f"{p['Record']['From']}.{p['Record']['FromPort']}"
        + (f">{p['Name']}" if not p["Type"].startswith("Primary") else "")
        for p in node["Ports"]["$values"]
        if "Record" in p
    ]
    if wires:
        parts[0] += " <- " + ", ".join(wires)
    params = node_params(node)
    if params:
        text = ", ".join(f"{k}={show(v)}" for k, v in params.items())
        parts.append(text if len(text) <= width else text[: width - 1] + "…")
    save = node.get("SaveDefinition")
    if save:
        state = "" if save.get("IsEnabled") else " (off)"
        parts.append(f"export {save.get('Filename')}.{save.get('Format')}{state}")
    if node.get("StateOverride"):
        parts.append(str(node["StateOverride"]).lower())
    mods = [str(m.get("Name")) for m in node.get("Modifiers", {}).get("$values", [])]
    if mods:
        parts.append("modifiers " + "+".join(mods))
    return " | ".join(parts)


def summary(doc: dict[str, Any]) -> dict[str, Any]:
    """Counts and the main facts of a terrain."""
    part = asset(doc)
    table = nodes(doc)
    kinds: dict[str, int] = {}
    for node in table.values():
        kinds[node_kind(node)] = kinds.get(node_kind(node), 0) + 1
    marks = [
        {
            "node": node["Id"],
            "name": node.get("Name"),
            "filename": save.get("Filename"),
            "format": formats.name(save.get("Format"), formats.g3_node(node)),
            "enabled": bool(save.get("IsEnabled")),
            "ports": ports,
        }
        for node, save, ports in exports(doc)
    ]
    auto = part.get("Automation", {})
    return {
        "gaea_version": doc.get("Metadata", {}).get("Version"),
        "resolution": build_resolution(part),
        "nodes": len(table),
        "wires": len(edges(doc)),
        "types": dict(sorted(kinds.items(), key=lambda kv: (-kv[1], kv[0]))),
        "exports": marks,
        "variables": list(auto.get("Variables", {})),
        "bindings": len(auto.get("Bindings", {}).get("$values", [])),
        "groups": [g.get("Name") for g in part["Terrain"].get("Groups", {}).values()],
        "notes": len(part["Terrain"].get("Notes", {})),
        "regions": [r.get("Name") for r in part["Terrain"].get("Regions", {}).get("$values", [])],
        "profiles": list(part.get("BuildProfiles", {})),
    }


def find(doc: dict[str, Any], search: str | None) -> list[dict[str, Any]]:
    """Nodes whose type or name contains ``search`` (all nodes without it), in flow order."""
    table = nodes(doc)
    key = norm(search or "")
    return [
        table[str(n)]
        for n in flow_order(doc)
        if not key or key in norm(node_kind(table[str(n)])) or key in norm(str(table[str(n)].get("Name", "")))
    ]


def trace(doc: dict[str, Any], node_id: int, up: bool) -> list[dict[str, Any]]:
    """The nodes a node depends on (``up``) or feeds, nearest first."""
    table = nodes(doc)
    return [table[str(n)] for n in reach(doc, node_id, up)]


def graph_diff(a: dict[str, Any], b: dict[str, Any]) -> list[str]:
    """What changed from terrain ``a`` to terrain ``b``, in graph terms (empty: the same graph)."""
    out: list[str] = []
    na, nb = nodes(a), nodes(b)
    for key in nb:
        if key not in na:
            out.append(f"+ node {label(nb[key])}")
    for key in na:
        if key not in nb:
            out.append(f"- node {label(na[key])}")
    for key in na:
        if key not in nb:
            continue
        old, new = na[key], nb[key]
        if node_kind(old) != node_kind(new):
            out.append(f"~ node {key}: type {node_kind(old)} -> {node_kind(new)}")
        if old.get("Name") != new.get("Name"):
            out.append(f"~ node {key}: name {old.get('Name')!r} -> {new.get('Name')!r}")
        pa, pb = node_params(old), node_params(new)
        for name in dict.fromkeys([*pa, *pb]):
            if pa.get(name) != pb.get(name):
                before = show(pa[name]) if name in pa else "default"
                after = show(pb[name]) if name in pb else "default"
                out.append(f"~ {label(new)}: {name} {before} -> {after}")
        for field in ("StateOverride", "NodeSize", "RenderIntentOverride"):
            if old.get(field) != new.get(field):
                out.append(f"~ {label(new)}: {field} {old.get(field)} -> {new.get(field)}")
        sa, sb = old.get("SaveDefinition"), new.get("SaveDefinition")
        text = [
            f"{s.get('Filename')}.{s.get('Format')}{'' if s.get('IsEnabled') else ' (off)'}" if s else "none"
            for s in (sa, sb)
        ]
        if text[0] != text[1]:
            out.append(f"~ {label(new)}: export {text[0]} -> {text[1]}")
        ma = [m.get("Name") for m in old.get("Modifiers", {}).get("$values", [])]
        mb = [m.get("Name") for m in new.get("Modifiers", {}).get("$values", [])]
        if ma != mb:
            out.append(f"~ {label(new)}: modifiers {ma} -> {mb}")
    ea, eb = set(edges(a)), set(edges(b))
    out += [f"+ wire {s}.{sp} -> {t}.{tp}" for s, sp, t, tp in sorted(eb - ea)]
    out += [f"- wire {s}.{sp} -> {t}.{tp}" for s, sp, t, tp in sorted(ea - eb)]
    ra = build_resolution(asset(a))
    rb = build_resolution(asset(b))
    if ra != rb:
        out.append(f"~ resolution {ra} -> {rb}")
    va, vb = asset(a)["Automation"]["Variables"], asset(b)["Automation"]["Variables"]
    for name in dict.fromkeys([*va, *vb]):
        if name not in va:
            out.append(f"+ variable {name}")
        elif name not in vb:
            out.append(f"- variable {name}")
        elif va[name].get("Value") != vb[name].get("Value"):
            out.append(f"~ variable {name}: {show(va[name].get('Value'))} -> {show(vb[name].get('Value'))}")
    return out


def output_kinds(doc: dict[str, Any]) -> dict[str, str]:
    """Output file stem (lower case) -> "height" | "mask" | "color", from the terrain's export marks.

    The render intent decides when it is set (20_render_intent); otherwise the primary output is a
    height map and every other port (Flow, Wear, Deposits ...) a mask.
    """
    out: dict[str, str] = {}
    for node, save, _ in exports(doc):
        intent = {"Mask": "mask", "Color": "color", "Heightfield": "height"}.get(
            str(node.get("RenderIntentOverride"))
        )
        for port in node["Ports"]["$values"]:
            if "Out" in port["Type"]:
                kind = intent or ("height" if port["Type"].startswith("Primary") else "mask")
                out[f"{save.get('Filename')}_{port['Name']}".lower()] = kind
        if node.get("$type", "").split(",")[0].endswith(".Export"):  # Swarm writes <Filename>.<ext>
            out[str(save.get("Filename")).lower()] = intent or "height"
    return out
