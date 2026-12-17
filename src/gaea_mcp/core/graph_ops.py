"""Tab and property operations on a loaded terrain. The caller saves a new version."""

from __future__ import annotations

import math
from copy import deepcopy
from typing import Any

from . import features as ft
from . import graph as g
from .errors import GaeaError
from .skeleton import asset, nodes
from .templates import get_templates

Doc = dict[str, Any]


def tabs(doc: Doc) -> list[Doc]:
    items = asset(doc)["Terrain"].get("GraphTabs", {}).get("$values")
    if not items:
        raise GaeaError("missing_tabs", "No graph tabs in this terrain")
    return items


def tab_lines(doc: Doc) -> list[str]:
    return [
        f"{tab.get('Index', 0)} {tab['Name']} | nodes "
        + ", ".join(key for key, n in nodes(doc).items() if n.get("GraphIndex", 0) == tab.get("Index", 0))
        for tab in tabs(doc)
    ]


def _tab(doc: Doc, ref: int | str) -> Doc:
    matches = [
        tab
        for tab in tabs(doc)
        if (
            tab.get("Index", 0) == ref
            if isinstance(ref, int)
            else tab["Name"].casefold() == ref.strip().casefold()
        )
    ]
    if len(matches) != 1:
        raise GaeaError(
            "unknown_tab", f"Expected one tab matching {ref!r}", "use list_tabs and its numeric index"
        )
    return matches[0]


def name_tab(doc: Doc, name: str, ref: int | str | None = None) -> str:
    name = name.strip()
    items = tabs(doc)
    if not name or any(tab["Name"].casefold() == name.casefold() for tab in items):
        raise GaeaError("bad_name", "Use a unique, nonempty tab name")
    if ref is None:
        index = max(tab.get("Index", 0) for tab in items) + 1
        items.append(
            {
                "Index": index,
                "Name": name,
                "Color": "Brass",
                "ZoomFactor": 1.0,
                "ViewportLocation": {"X": 25000.0, "Y": 25000.0},
            }
        )
    else:
        _tab(doc, ref)["Name"] = name
    return f"tab {name!r}"


def move_to_tab(doc: Doc, refs: list[int | str], name: str) -> str:
    tab = _tab(doc, name)
    ids = {g.find_node(doc, ref)["Id"] for ref in refs}
    if not ids:
        raise GaeaError("missing_argument", "Select at least one node")
    for group in asset(doc)["Terrain"].get("Groups", {}).values():
        if ids.intersection(group["Children"]["$values"]):
            raise GaeaError("grouped_node", f"Ungroup {group['Id']} before moving its nodes")
    for ident in ids:
        ft._set_tail(doc, ident, "GraphIndex", tab.get("Index") or None, get_templates())
    return f"moved {len(ids)} nodes to {name!r}"


def position_node(node: Doc, xy: list[float]) -> str:
    if len(xy) != 2 or not all(math.isfinite(x) and abs(x) < 1e38 for x in xy):
        raise GaeaError("bad_value", "Use two finite graph coordinates")
    node["Position"] = {"X": g.f32(xy[0]), "Y": g.f32(xy[1])}
    return f"positioned {node['Id']} at {xy}"


def copy_properties(source: Doc, dest: Doc) -> str:
    kind = g.node_kind(source)
    if kind != g.node_kind(dest) or source is dest:
        raise GaeaError("bad_target", "Select two different nodes of the same type")
    template = g.lookup_template(get_templates(), kind)
    if kind == "Mixer" and g.mixer_layers(source) != g.mixer_layers(dest):
        raise GaeaError("bad_target", "Use Mixers with the same number of layers")
    keys = set(template.param_keys) - {"PortCount"}
    for key in keys:
        if key in source:
            dest[key] = deepcopy(source[key])
        else:
            dest.pop(key, None)
    g.sort_node(dest, template)
    return f"copied {kind} properties from {source['Id']} to {dest['Id']}"


def preview(doc: Doc, ident: int, action: str, on: bool) -> str:
    key = {"lock_preview": "LockedNode", "set_underlay": "UnderlayNode"}[action]
    state = asset(doc)["State"]
    if on:
        state[key] = ident
    elif state.get(key) == ident:
        del state[key]
    else:
        raise GaeaError("bad_target", f"{ident} is not the current {key}")
    return f"{key} {ident} {'on' if on else 'off'}"
