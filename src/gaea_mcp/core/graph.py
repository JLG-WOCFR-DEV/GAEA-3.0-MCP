"""Build and edit terrain graphs in memory: nodes, parameters, connections, export marks, layout.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

Two levels:
- the plain functions (``add_node``, ``connect``, ``set_param``, ``mark_export``) write exactly what they
  are given; the author's tests rebuild Gaea's own files with them, byte for byte;
- the engine functions (``create_node``, ``set_params``, ``remove_node``, ``duplicate_node``,
  ``replace_node``, ``disconnect``, ``insert_between``, ``auto_layout``, ``from_spec``) are what the
  tools call: they check parameter types, write the keys Gaea always writes, and return warnings.

JSON shapes used here (seen in every example and capture):
- port: ``Name, Type, [Record], IsExporting, Parent`` — ``Parent`` is the node object itself.
- connection: lives on the target's input port as ``Record: From, To, FromPort, ToPort, IsValid``.
- export mark: ``SaveDefinition: Node, Filename, Format, IsEnabled, DisabledInProfiles`` on the node.

Nothing here writes a file and nothing here validates the whole graph (core/validator.py does).
"""

from __future__ import annotations

import copy
import difflib
import random
import re
from collections.abc import Iterator, Mapping
from typing import Any

from ..config import Config
from . import formats, scale
from .catalog import build_resolution, norm
from .errors import GaeaError
from .params import ParamInfo, coerce, node_rank, param_info
from .serializer import f32
from .skeleton import asset, is_gaea3, new_terrain, nodes
from .templates import NodeTemplate, Templates

FIRST_NODE_ID = 101
ORIGIN = (26000.0, 26000.0)  # layered layout, origin 26000/26000
X_STEP = 300.0
Y_STEP = 250.0
PORT_KEYS = ("Name", "DisplayName", "Type", "Record", "IsExporting", "Parent", "PortalState")
SPEC_KEYS = {"name", "resolution", "width_m", "relief_m", "nodes", "edges", "exports", "variables"}
LOOP_NODES = ("LoopBegin", "LoopEnd")
MAX_COMBINE_INPUTS = 4  # Combine with Input3 and Input4 (PortCount 3, 4) is the largest saved shape
SEED_RANGE = (1, 65535)  # seeds in Gaea-saved files are 16-bit numbers
# Keys Gaea writes for every saved node of a type; value used for a new node.
ALWAYS_WRITTEN: dict[str, dict[str, Any]] = {"Combine": {"PortCount": 2}, "SatMap": {"LibraryItem": 0}}
UNSUPPORTED_NEW: dict[str, str] = {}
# Mixer (the 7 saved Mixers agree on all of this): ``PortCount`` is twice the
# number of layers, ``Layer1`` … ``Layer15`` are always written. A layer that was never touched is
# ``{Range {X: 0.15 * n (at most 0.9), Y: 1}, Order: n - 1, Index: n - 1}`` (0 is not written); a layer
# that is in use also has its ``Color``. Colours past layer four are editor swatches.
MIXER_LAYERS = 15
MAX_MIXER_LAYERS = MIXER_LAYERS
MIXER_COLORS = (
    (0.9046612, 0.097587354, 0.2961383),
    (0.25818288, 0.8307699, 0.9559733),
    (1.0, 0.8796224, 0.09530747),
    (0.2622507, 0.38642946, 0.8468732),
    (0.96, 0.51, 0.19),
    (0.57, 0.12, 0.71),
    (0.27, 0.94, 0.94),
    (0.94, 0.20, 0.90),
    (0.74, 0.96, 0.05),
    (0.98, 0.75, 0.75),
    (0.0, 0.50, 0.50),
    (0.90, 0.75, 1.0),
    (0.60, 0.39, 0.14),
    (1.0, 0.98, 0.78),
    (0.50, 0.0, 0.0),
)
BLEND_MODES = tuple(
    (
        "Blend Add Screen Subtract Difference Multiply Divide Divide2 Max Min Hypotenuse Overlay "
        "Power Exclusion Dodge Burn SoftLight HardLight PinLight GrainMerge GrainExtract Reflect Glow Phoenix"
    ).split()
)
MIXER_LAYER_KEYS = (  # saved order; Mask and BlendMode were never saved in one layer
    "Mask",
    "BlendMode",
    "Blending",
    "Range",
    "Range2",
    "Falloff",
    "Falloff2",
    "Warp",
    "Size",
    "Color",
    "IsVisible",
    "IsSimplified",
    "Order",
    "Index",
)
MIXER_LAYER_TYPES = {
    "Mask": "str",
    "BlendMode": "str",
    "Blending": "float",
    "Range": "float2",
    "Range2": "float2",
    "Falloff": "float",
    "Falloff2": "float",
    "Warp": "float",
    "Size": "float",
    "Color": "color",
    "Order": "int",
    "IsVisible": "bool",
    "IsSimplified": "bool",
}
MIXER_MASKS = ("Height", "Slope", "Both", "Constant", "Custom")  # Height = the key is not written
LAYER_KEY = re.compile(r"^layer(\d+)$", re.IGNORECASE)
MIXER_PORT = re.compile(r"^(layer|mask|maskout)(\d+)$", re.IGNORECASE)
# Node types Gaea has saved with an extra ``Mask`` input as their last port.
MASK_PORT_SEEN = ("Adjust", "Erosion2", "GraphicEQ", "GroundTexture", "Height", "Transpose")


def _reorder(obj: dict[str, Any], rank: Any) -> None:
    """Sort a dict's keys in place (the object keeps its identity: other objects point at it)."""
    items = sorted(obj.items(), key=lambda kv: rank(kv[0]))
    obj.clear()
    obj.update(items)


def node_kind(node: Mapping[str, Any]) -> str:
    """``Erosion2`` from ``QuadSpinner.Gaea.Nodes.Erosion2, Gaea.Nodes``."""
    return str(node.get("$type", "")).split(",")[0].rsplit(".", 1)[-1]


def get_node(doc: dict[str, Any], node_id: int) -> dict[str, Any]:
    node = nodes(doc).get(str(node_id))
    if node is None:
        raise GaeaError("unknown_node_id", f"No node with id {node_id}", "use inspect summary for the ids")
    return node


def find_node(doc: dict[str, Any], ref: int | str) -> dict[str, Any]:
    """A node by Id (``732`` or ``"732"``) or by its unique name (``"Erosion2"``)."""
    table = nodes(doc)
    if isinstance(ref, int) or str(ref).strip().lstrip("-").isdigit():
        return get_node(doc, int(ref))
    named = [n for n in table.values() if norm(str(n.get("Name", ""))) == norm(str(ref))]
    if not named:
        named = [n for n in table.values() if norm(node_kind(n)) == norm(str(ref))]
    if not named and is_gaea3(doc):
        from .g3compat import ALIASES

        native = next((name for gui, name in ALIASES.items() if norm(gui) == norm(str(ref))), None)
        if native:
            named = [n for n in table.values() if node_kind(n) == native]
    if len(named) == 1:
        return named[0]
    if not named:
        names = [str(n.get("Name")) for n in table.values()]
        close = difflib.get_close_matches(str(ref), names, n=5, cutoff=0.4)
        raise GaeaError(
            "unknown_node_ref", f"No node named {ref!r}", "close: " + ", ".join(close or names[:8])
        )
    ids = ", ".join(str(n["Id"]) for n in named)
    raise GaeaError("ambiguous_node", f"{len(named)} nodes are named {ref!r}", f"use an id: {ids}")


def lookup_template(templates: Templates | Mapping[str, NodeTemplate], name: str) -> NodeTemplate:
    """The template of a node type; an unknown name is answered with the 5 closest real names."""
    table = templates.nodes if isinstance(templates, Templates) else templates
    found = (
        templates.resolve(name)
        if isinstance(templates, Templates)
        else (table.get(name) or next((t for n, t in table.items() if norm(n) == norm(name)), None))
    )
    if found is None:
        from .g3compat import replacement

        meta = templates.meta if isinstance(templates, Templates) else {}
        instead = replacement(name)
        if instead and str(meta.get("gaea_version", "")).startswith("3"):
            raise GaeaError("retired_node", f"Gaea 3 has no {name} node", f"use {instead}")
        low = {n.lower(): n for n in table}
        close = [low[c] for c in difflib.get_close_matches(name.lower(), list(low), n=5, cutoff=0.3)]
        raise GaeaError(
            "unknown_node",
            f"No node type {name!r}",
            ("closest: " + ", ".join(close)) if close else "use catalog list_nodes",
        )
    return found


def next_id(doc: dict[str, Any]) -> int:
    """A free id: nodes, groups and notes share one 3-digit number space in Gaea's files."""
    terrain = asset(doc)["Terrain"]
    used = {int(k) for part in ("Nodes", "Groups", "Notes") for k in terrain.get(part, {})}
    candidate = max(used, default=FIRST_NODE_ID - 1) + 1
    if candidate > 999:
        candidate = next((n for n in range(100, 1000) if n not in used), candidate)
    return candidate


# -- plain functions (exact writes) ----------------------------------------------------------------


def add_node(
    doc: dict[str, Any],
    template: NodeTemplate,
    params: Mapping[str, Any] | None = None,
    node_id: int | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    """Add a node of the template's type; returns the node object."""
    table = nodes(doc)
    if node_id is None:
        node_id = next_id(doc)
    if str(node_id) in table:
        raise GaeaError("duplicate_node_id", f"Node id {node_id} is already used", "omit the id")
    spots = [n["Position"] for n in table.values()]
    right = max(spots, key=lambda p: p.get("X", 0.0), default=None)
    node: dict[str, Any] = {"$type": template.json_type}
    for key, value in (params or {}).items():
        node[param_key(template, key)] = value
    node["Id"] = node_id
    if template.version is not None:
        node["Version"] = template.version
    node["Name"] = name or template.name
    node["Position"] = (
        {"X": ORIGIN[0], "Y": ORIGIN[1]}
        if right is None
        else {"X": f32(right.get("X", 0.0) + X_STEP), "Y": right.get("Y", ORIGIN[1])}
    )
    if is_gaea3(doc):
        node["Directives"] = []  # Gaea 3 writes an empty plain list on every node
    node["Ports"] = {
        "$values": [
            new_port(node, port, kind, template.port_display.get(port)) for port, kind in template.ports
        ]
    }
    node["Modifiers"] = {"$values": []}
    sort_node(node, template)
    table[str(node_id)] = node
    return node


def new_port(node: dict[str, Any], name: str, kind: str, display: str | None = None) -> dict[str, Any]:
    """A port as Gaea saves a fresh one; Gaea 3 nodes (with ``Directives``) also get ``DisplayName``."""
    port: dict[str, Any] = {"Name": name}
    if "Directives" in node:
        port["DisplayName"] = display or name
    port.update(Type=kind, IsExporting=True, Parent=node)
    return port


def sort_node(node: dict[str, Any], template: NodeTemplate) -> None:
    """Put a node's keys into Gaea's order: ``$type``, parameters, then ``Id`` … ``Modifiers``."""
    _reorder(node, node_rank(template))


def param_key(template: NodeTemplate, name: str) -> str:
    """The JSON key of a parameter given by JSON key or GUI name; only keys Gaea has saved are known."""
    real = template.key(name)
    if real is None:
        raise GaeaError(
            "unknown_param",
            f"{template.name} has no saved parameter {name!r}",
            "known: " + (", ".join(template.param_keys) or "none"),
        )
    return real


def set_param(doc: dict[str, Any], node_id: int, template: NodeTemplate, name: str, value: Any) -> str:
    """Set one parameter of a node as given, keeping Gaea's key order; returns the JSON key."""
    node = get_node(doc, node_id)
    key = param_key(template, name)
    node[key] = value
    sort_node(node, template)
    return key


def find_port(node: dict[str, Any], name: str, want: str) -> dict[str, Any]:
    ports = node["Ports"]["$values"]
    port = next((p for p in ports if p["Name"].lower() == name.lower()), None)
    if port is None:
        shown = [
            p
            for p in ports
            if want in p["Type"] and str(p.get("DisplayName", "")).casefold() == name.casefold()
        ]
        if len(shown) == 1 and name:
            port = shown[0]
    names = ", ".join(p["Name"] for p in ports if want in p["Type"])
    if port is None:
        raise GaeaError("unknown_port", f"{node['Name']} has no port {name!r}", f"{want} ports: {names}")
    if want not in port["Type"]:
        raise GaeaError("wrong_port", f"{node['Name']}.{port['Name']} is not an {want} port", f"use: {names}")
    return port


def _grow_combine(node: dict[str, Any], port: str) -> None:
    """Combine grows inputs when wired: ``Input3`` with ``PortCount`` 3, ``Input4`` with 4 (11 + 1 files)."""
    if node_kind(node) != "Combine" or not port.lower().startswith("input"):
        return
    wanted = port[5:]
    if not wanted.isdigit() or not 3 <= int(wanted) <= MAX_COMBINE_INPUTS:
        return
    ports = node["Ports"]["$values"]
    have = {p["Name"] for p in ports}
    for index in range(3, int(wanted) + 1):
        if f"Input{index}" not in have:
            ports.append(new_port(node, f"Input{index}", "In"))
    node["PortCount"] = max(int(node.get("PortCount", 2)), int(wanted))


def _mixer_default(index: int, used: bool) -> dict[str, Any]:
    """Layer ``index`` (1-based) of a new Mixer, as Gaea saves a layer nobody has edited."""
    layer: dict[str, Any] = {"Range": {"X": f32(min(0.15 * index, 0.9)), "Y": 1.0}}
    if used and index <= len(MIXER_COLORS):
        red, green, blue = MIXER_COLORS[index - 1]
        layer["Color"] = {"R": red, "G": green, "B": blue}
    if index > 1:
        layer.update(Order=index - 1, Index=index - 1)
    return layer


def mixer_layers(node: Mapping[str, Any]) -> int:
    """How many layers of a Mixer are in use (``PortCount`` is twice that)."""
    return int(node.get("PortCount", 2)) // 2


def _grow_mixer(node: dict[str, Any], layers: int) -> None:
    """Give a Mixer ``layers`` layers: the ports ``LayerN``, ``MaskN``, ``MaskOutN`` and the layer colour."""
    if layers > MAX_MIXER_LAYERS:
        raise GaeaError(
            "too_many_layers",
            f"A Mixer built here has at most {MAX_MIXER_LAYERS} layers (asked: {layers})",
            "chain a second Mixer, or add the layer in Gaea",
        )
    ports = node["Ports"]["$values"]
    for index in range(mixer_layers(node) + 1, layers + 1):
        for name, kind in ((f"Layer{index}", "In"), (f"Mask{index}", "In"), (f"MaskOut{index}", "Out")):
            if not any(p["Name"] == name for p in ports):
                ports.append(new_port(node, name, kind))
        layer = node.setdefault(f"Layer{index}", _mixer_default(index, used=False))
        if "Color" not in layer:
            red, green, blue = MIXER_COLORS[index - 1]
            layer["Color"] = {"R": red, "G": green, "B": blue}
            _reorder(
                layer, lambda k: MIXER_LAYER_KEYS.index(k) if k in MIXER_LAYER_KEYS else len(MIXER_LAYER_KEYS)
            )
        node["PortCount"] = 2 * index


def set_mixer_layer(node: dict[str, Any], index: int, values: Mapping[str, Any]) -> None:
    """Set keys of one Mixer layer (``{"Mask": "Slope", "Range": [0.3, 0.7], "Falloff": 0.05}``).

    Only the keys Gaea has saved in a layer are accepted. A value that equals Gaea's zero default is
    not written (``Order`` 0, a zero ``X``/``Y``), as in the saved files.
    """
    if not 1 <= index <= MAX_MIXER_LAYERS:
        raise GaeaError(
            "too_many_layers", f"Mixer layers 1 to {MAX_MIXER_LAYERS} can be set, not {index}", "use fewer"
        )
    if not isinstance(values, Mapping):
        raise GaeaError("bad_value", f"Mixer.Layer{index} needs an object", 'pass {"Mask": "Slope", …}')
    names = {norm(key): key for key in MIXER_LAYER_TYPES}
    checked: dict[str, Any] = {}
    for name, value in values.items():
        key = names.get(norm(str(name)))
        if key is None:
            raise GaeaError(
                "unknown_param",
                f"A Mixer layer has no key {name!r}",
                "known: " + ", ".join(MIXER_LAYER_TYPES),
            )
        found = coerce(ParamInfo(f"Layer{index}.{key}", True, MIXER_LAYER_TYPES[key]), value, "Mixer")
        if key == "Mask":
            found = next((m for m in MIXER_MASKS if norm(m) == norm(found)), None)
            if found is None:
                raise GaeaError(
                    "bad_value", f"Mixer.Layer{index}.Mask: {value!r}", "one of " + "|".join(MIXER_MASKS)
                )
        if key == "BlendMode":
            found = coerce(ParamInfo("BlendMode", True, "enum", BLEND_MODES), value, "Mixer")
        if key == "Order" and (not isinstance(found, int) or not 0 <= found < MIXER_LAYERS):
            raise GaeaError("bad_value", "Mixer layer order must be 0..14")
        checked[key] = found
    _grow_mixer(node, index)
    layer = node[f"Layer{index}"]
    for key, found in checked.items():
        if isinstance(found, dict):
            found = {part: number for part, number in found.items() if number}
        empty = found in ({}, 0) and key in ("Range", "Range2", "Order") or (key, found) == ("Mask", "Height")
        if empty:
            layer.pop(key, None)
        else:
            layer[key] = found
    _reorder(layer, lambda k: MIXER_LAYER_KEYS.index(k) if k in MIXER_LAYER_KEYS else len(MIXER_LAYER_KEYS))


def grow_port(node: dict[str, Any], port: str, mask: bool = False) -> None:
    """Add the port a wire needs when it is one that Gaea adds on demand.

    Combine ``Input3``/``Input4``, the ports of a further Mixer layer, and (``mask``) the extra ``Mask``
    input that Gaea-saved nodes carry as their last port.
    """
    kind = node_kind(node)
    _grow_combine(node, port)
    found = MIXER_PORT.match(port) if kind == "Mixer" else None
    if found and not 1 <= int(found[2]) <= MIXER_LAYERS:
        raise GaeaError("too_many_layers", "Mixer ports use layers 1..15")
    if found and int(found.group(2)) > mixer_layers(node):
        _grow_mixer(node, int(found.group(2)))
    ports = node["Ports"]["$values"]
    if mask and port.lower() == "mask" and kind != "Mixer" and all(p["Name"] != "Mask" for p in ports):
        if any(p["Type"].startswith("PrimaryIn") for p in ports):
            ports.append(new_port(node, "Mask", "In"))


def connect(
    doc: dict[str, Any], from_id: int, to_id: int, from_port: str = "Out", to_port: str = "In"
) -> None:
    """Connect an output port to an input port. The record is stored on the target's input port."""
    grow_port(get_node(doc, from_id), from_port)
    source = find_port(get_node(doc, from_id), from_port, "Out")
    grow_port(get_node(doc, to_id), to_port, mask=True)
    target = find_port(get_node(doc, to_id), to_port, "In")
    if "Record" in target:
        raise GaeaError(
            "port_in_use", f"Port {target['Name']} of node {to_id} is connected", "disconnect first"
        )
    if from_id == to_id:
        raise GaeaError("self_connection", f"Node {to_id} cannot feed itself", "pick another source")
    target["Record"] = {
        "From": from_id,
        "To": to_id,
        "FromPort": source["Name"],
        "ToPort": target["Name"],
        "IsValid": True,
    }
    _reorder(target, PORT_KEYS.index)


def mark_export(
    doc: dict[str, Any],
    node_id: int,
    template: NodeTemplate,
    filename: str | None = None,
    fmt: str = "EXR",
) -> None:
    """Mark a node for export (the GUI's F3)."""
    node = get_node(doc, node_id)
    node["SaveDefinition"] = {
        "Node": node_id,
        "Filename": filename or node["Name"],
        "Format": formats.stored(doc, fmt),
        "IsEnabled": True,
        "DisabledInProfiles": {"$values": []},
    }
    sort_node(node, template)


def unmark_export(doc: dict[str, Any], node_id: int) -> None:
    """Remove a node's export mark (capture 03_note: a node never marked has no ``SaveDefinition``)."""
    get_node(doc, node_id).pop("SaveDefinition", None)


# -- reading the graph -----------------------------------------------------------------------------


def records(doc: dict[str, Any]) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    """Every connection as (input port, record)."""
    for node in nodes(doc).values():
        for port in node.get("Ports", {}).get("$values", []):
            record = port.get("Record")
            if isinstance(record, dict):
                yield port, record


def edges(doc: dict[str, Any]) -> list[tuple[int, str, int, str]]:
    """Every connection as (from id, from port, to id, to port)."""
    return [(r["From"], r["FromPort"], r["To"], r["ToPort"]) for _, r in records(doc)]


def reach(doc: dict[str, Any], node_id: int, up: bool) -> list[int]:
    """Node ids upstream (``up``) or downstream of a node, nearest first, without the node itself."""
    get_node(doc, node_id)
    links: dict[int, list[int]] = {}
    for source, _, target, _ in edges(doc):
        key, value = (target, source) if up else (source, target)
        links.setdefault(key, []).append(value)
    seen, queue = [node_id], [node_id]
    while queue:
        for other in links.get(queue.pop(0), []):
            if other not in seen:
                seen.append(other)
                queue.append(other)
    return seen[1:]


def exports(doc: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any], list[str]]]:
    """Export marks as (node, SaveDefinition, exported output port names)."""
    out = []
    for node in nodes(doc).values():
        save = node.get("SaveDefinition")
        if isinstance(save, dict):
            ports = [
                p["Name"]
                for p in node["Ports"]["$values"]
                if "Out" in p.get("Type", "") and p.get("IsExporting")
            ]
            out.append((node, save, ports))
    return out


# -- engine ----------------------------------------------------------------------------------------


def set_params(node: dict[str, Any], template: NodeTemplate, params: Mapping[str, Any] | None) -> list[str]:
    """Set parameters by JSON key or GUI name with type checks; returns warnings (unverified keys)."""
    warnings: list[str] = []
    for name, value in (params or {}).items():
        layer = LAYER_KEY.match(str(name).replace(" ", "")) if template.name == "Mixer" else None
        if layer:
            set_mixer_layer(node, int(layer.group(1)), value)
            continue
        if template.name == "Mixer" and norm(name) == "portcount":
            raise GaeaError("bad_value", "PortCount is derived from Layer1..Layer15")
        info = param_info(template, name)
        node[info.key] = coerce(info, value, template.name)
        note = info.warning(template.name)
        if note:
            warnings.append(note)
    sort_node(node, template)
    return warnings


def check_params(template: NodeTemplate, params: Mapping[str, Any]) -> None:
    """Raise for the first parameter that cannot be set, before anything is changed."""
    probe: dict[str, Any] = {"$type": template.json_type, "Id": 0, "Ports": {"$values": []}}
    if template.name == "Mixer":
        probe["PortCount"] = 2 * MAX_MIXER_LAYERS
        for index in range(1, MIXER_LAYERS + 1):
            probe[f"Layer{index}"] = _mixer_default(index, used=True)
    set_params(probe, template, params)


def create_node(
    doc: dict[str, Any],
    template: NodeTemplate,
    params: Mapping[str, Any] | None = None,
    name: str | None = None,
    position: tuple[float, float] | None = None,
    rng: random.Random | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Add a node the way Gaea's GUI would: checked parameters, a random ``Seed``, the always-written keys."""
    if template.name in UNSUPPORTED_NEW:
        raise GaeaError(
            "node_unsupported", f"A new {template.name} cannot be built yet", UNSUPPORTED_NEW[template.name]
        )
    node = add_node(doc, template, name=name)
    if template.name == "Mixer":
        # Captures may already include extra layers. Always start with exactly one.
        ports = node["Ports"]["$values"]
        ports[:] = [p for p in ports if not (match := MIXER_PORT.match(p["Name"])) or int(match[2]) == 1]
        node["PortCount"] = 2
        for index in range(1, MIXER_LAYERS + 1):
            node[f"Layer{index}"] = _mixer_default(index, used=index == 1)
    try:
        warnings = set_params(node, template, params)
    except GaeaError:
        del nodes(doc)[str(node["Id"])]
        raise
    seed = template.params.get("Seed", {})
    # Also for a type saved only once: without the key Swarm draws a seed per build (test builds).
    if "Seed" not in node and seed.get("n") == template.instances:
        node["Seed"] = (rng or random).randint(*SEED_RANGE)
    for key, value in ALWAYS_WRITTEN.get(template.name, {}).items():
        node.setdefault(key, value)
    if position is not None:
        node["Position"] = {"X": f32(position[0]), "Y": f32(position[1])}
    sort_node(node, template)
    return node, warnings


def disconnect(doc: dict[str, Any], to_id: int, to_port: str = "In") -> tuple[int, str]:
    """Remove the wire that ends at an input port; returns (source id, source port)."""
    target = find_port(get_node(doc, to_id), to_port, "In")
    record = target.pop("Record", None)
    if record is None:
        raise GaeaError(
            "not_connected", f"Port {target['Name']} of node {to_id} has no wire", "nothing to do"
        )
    target.pop("PortalState", None)
    _drop_unused_portal(doc, record["From"], record["FromPort"])
    return record["From"], record["FromPort"]


def _drop_unused_portal(doc: dict[str, Any], node_id: int, port_name: str) -> None:
    """A publishing port with no consuming port left is an ordinary port again."""
    source = nodes(doc).get(str(node_id))
    if source is None:
        return
    port = next((p for p in source["Ports"]["$values"] if p["Name"] == port_name), None)
    if port is None or "PortalState" not in port:
        return
    still = any(
        r["From"] == node_id and r["FromPort"] == port_name and "PortalState" in p for p, r in records(doc)
    )
    if not still:
        del port["PortalState"]


def remove_node(doc: dict[str, Any], node_id: int) -> int:
    """Delete a node and everything that points at it; returns wires removed."""
    get_node(doc, node_id)
    part = asset(doc)
    removed = 0
    for port, record in list(records(doc)):
        if record["From"] == node_id and record["To"] != node_id:
            del port["Record"]
            port.pop("PortalState", None)
            removed += 1
        elif record["To"] == node_id:
            removed += 1
    del nodes(doc)[str(node_id)]
    for _, record in list(records(doc)):
        _drop_unused_portal(doc, record["From"], record["FromPort"])
    for group in part["Terrain"].get("Groups", {}).values():
        group["Children"]["$values"][:] = [n for n in group["Children"]["$values"] if n != node_id]
    marks = part["State"]["NodeBookmarks"]["$values"]
    marks[:] = [n for n in marks if n != node_id]
    auto = part["Automation"]
    auto["Bindings"]["$values"][:] = [b for b in auto["Bindings"]["$values"] if b["Node"] != node_id]
    for key in [k for k in auto["Expressions"] if k.split("_", 1)[0] == str(node_id)]:
        del auto["Expressions"][key]
    if part["State"].get("SelectedNode") == node_id:
        part["State"]["SelectedNode"] = -1
    for key in ("UnderlayNode", "LockedNode"):
        if part["State"].get(key) == node_id:
            del part["State"][key]
    return removed


def duplicate_node(doc: dict[str, Any], node_id: int, keep_inputs: bool = True) -> dict[str, Any]:
    """Copy a node with its parameters and modifiers; the copy has no export mark and feeds nothing."""
    source = get_node(doc, node_id)
    node = copy.deepcopy(source)  # ports and modifiers of the copy point at the copy
    new = next_id(doc)
    node["Id"] = new
    node.pop("SaveDefinition", None)
    node["Position"] = {
        "X": f32(source["Position"].get("X", 0.0) + 40.0),
        "Y": f32(source["Position"].get("Y", 0.0) + Y_STEP),
    }
    for port in node["Ports"]["$values"]:
        port.pop("PortalState", None)
        if "Record" in port:
            if keep_inputs:
                port["Record"]["To"] = new
            else:
                del port["Record"]
        if "Out" in port["Type"]:
            port["IsExporting"] = True
            _reorder(port, PORT_KEYS.index)
    nodes(doc)[str(new)] = node
    return node


def replace_node(
    doc: dict[str, Any], node_id: int, template: NodeTemplate, params: Mapping[str, Any] | None = None
) -> tuple[dict[str, Any], list[str]]:
    """Swap a node for one of another type (GUI: Ctrl+Q), keeping its id, place and matching wires.

    Wires on ports the new type does not have are dropped and reported in the warnings.
    """
    old = get_node(doc, node_id)
    table = nodes(doc)
    keys = list(table)
    consumers = [(p, r) for p, r in records(doc) if r["From"] == node_id]
    del table[str(node_id)]
    try:
        new, warnings = create_node(doc, template, params)
    except GaeaError:
        table[str(node_id)] = old
        _reorder(table, keys.index)
        raise
    del table[str(new["Id"])]
    new["Id"] = node_id
    if old["Name"] != node_kind(old):
        new["Name"] = old["Name"]
    new["Position"] = old["Position"]
    for key in ("NodeSize", "StateOverride", "GraphIndex"):
        if key in old:
            new[key] = old[key]
    if "SaveDefinition" in old:
        new["SaveDefinition"] = old["SaveDefinition"]
    new["Modifiers"] = old["Modifiers"]
    for modifier in new["Modifiers"]["$values"]:
        modifier["Parent"] = new
    table[str(node_id)] = new
    _reorder(table, keys.index)
    for port in old["Ports"]["$values"]:
        record = port.get("Record")
        if record is None:
            continue
        grow_port(new, port["Name"], mask=True)
        match = next((p for p in new["Ports"]["$values"] if p["Name"] == port["Name"]), None)
        if match is None or "In" not in match["Type"]:
            warnings.append(f"wire {record['From']}.{record['FromPort']} -> {port['Name']} dropped")
            _drop_unused_portal(doc, record["From"], record["FromPort"])
            continue
        match["Record"] = record
        if "PortalState" in port:
            match["PortalState"] = port["PortalState"]
        _reorder(match, PORT_KEYS.index)
    outs = {p["Name"]: p for p in new["Ports"]["$values"] if "Out" in p["Type"]}
    for port, record in consumers:
        if record["FromPort"] not in outs:
            del port["Record"]
            port.pop("PortalState", None)
            warnings.append(f"wire {record['FromPort']} -> {record['To']}.{record['ToPort']} dropped")
        elif "PortalState" in port:
            outs[record["FromPort"]]["PortalState"] = "Publishing"
    sort_node(new, template)
    return new, warnings


def primary_port(node: dict[str, Any], want: str) -> str:
    """Name of the node's primary input (``want`` = "In") or output ("Out") port."""
    ports = node["Ports"]["$values"]
    found = next((p for p in ports if p["Type"].startswith(f"Primary{want}")), None)
    found = found or next((p for p in ports if want in p["Type"]), None)
    if found is None:
        raise GaeaError("no_port", f"{node['Name']} has no {want} port", "pick another node")
    return found["Name"]


def insert_between(
    doc: dict[str, Any],
    from_id: int,
    to_id: int,
    template: NodeTemplate,
    params: Mapping[str, Any] | None = None,
    to_port: str | None = None,
    name: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Put a new node on the wire from one node to another (primary input and output of the new node)."""
    target = get_node(doc, to_id)
    wires = [
        p
        for p in target["Ports"]["$values"]
        if p.get("Record", {}).get("From") == from_id
        and (to_port is None or p["Name"].lower() == to_port.lower())
    ]
    if not wires:
        raise GaeaError("not_connected", f"No wire from node {from_id} to node {to_id}", "connect them first")
    if len(wires) > 1:
        names = ", ".join(p["Name"] for p in wires)
        raise GaeaError(
            "ambiguous_wire", f"{len(wires)} wires go from {from_id} to {to_id}", f"to_port: {names}"
        )
    port = wires[0]
    record = port["Record"]
    a, b = get_node(doc, from_id)["Position"], target["Position"]
    middle = ((a.get("X", 0.0) + b.get("X", 0.0)) / 2, (a.get("Y", 0.0) + b.get("Y", 0.0)) / 2)
    node, warnings = create_node(doc, template, params, name=name, position=middle)
    try:
        primary_in, primary_out = primary_port(node, "In"), primary_port(node, "Out")
    except GaeaError:
        del nodes(doc)[str(node["Id"])]
        raise
    del port["Record"]
    connect(doc, from_id, node["Id"], record["FromPort"], primary_in)
    connect(doc, node["Id"], to_id, primary_out, port["Name"])
    return node, warnings


def auto_layout(doc: dict[str, Any]) -> int:
    """Lay the nodes out in layers, left to right: X step 300, Y step 250, origin 26000/26000.

    A node's layer is one more than its deepest source. Inside a layer nodes are ordered by the rows
    of their sources, so a chain stays on one line. Group boxes are refitted around their nodes.
    """
    table = nodes(doc)
    sources: dict[int, list[int]] = {int(k): [] for k in table}
    for source, _, target, _ in edges(doc):
        if source in sources and target in sources and source != target:
            sources[target].append(source)
    layer: dict[int, int] = {}

    def depth(node_id: int, trail: tuple[int, ...] = ()) -> int:
        if node_id in layer:
            return layer[node_id]
        if node_id in trail:  # a cycle: stop here
            return 0
        found = 1 + max((depth(s, (*trail, node_id)) for s in sources[node_id]), default=-1)
        layer[node_id] = found
        return found

    for node_id in sources:
        depth(node_id)
    row: dict[int, float] = {}
    order = list(sources)
    for level in range(max(layer.values(), default=-1) + 1):
        members = [n for n in order if layer[n] == level]

        def weight(node_id: int) -> tuple[float, int]:
            rows = [row[s] for s in sources[node_id] if s in row]
            return (sum(rows) / len(rows) if rows else float(len(row)), order.index(node_id))

        for index, node_id in enumerate(sorted(members, key=weight)):
            row[node_id] = float(index)
            table[str(node_id)]["Position"] = {
                "X": ORIGIN[0] + X_STEP * level,
                "Y": ORIGIN[1] + Y_STEP * index,
            }
    for group in asset(doc)["Terrain"].get("Groups", {}).values():
        spots = [table[str(n)]["Position"] for n in group["Children"]["$values"] if str(n) in table]
        if spots:
            left, top = min(p["X"] for p in spots), min(p["Y"] for p in spots)
            group["Position"] = {"X": f32(left - 20.0), "Y": f32(top - 40.0)}
            group["Size"] = {
                "X": f32(max(p["X"] for p in spots) - left + 280.0),
                "Y": f32(max(p["Y"] for p in spots) - top + 270.0),
            }
    return len(table)


def from_spec(
    spec: Mapping[str, Any],
    templates: Templates | Mapping[str, NodeTemplate],
    cfg: Config | None = None,
    warnings: list[str] | None = None,
    seed: int | None = None,
) -> dict[str, Any]:
    """Build a terrain document from a GraphSpec; warnings go into ``warnings``.

    With ``seed`` every node seed the spec does not set is drawn from ``random.Random(seed)`` in node
    order, so the same spec and seed give the same file (presets).
    """
    from ..config import get_config
    from . import features, g3compat  # features builds on this module

    extra = set(spec) - SPEC_KEYS
    if extra:
        raise GaeaError("spec_unsupported", f"Not supported: {sorted(extra)}", "remove these keys")
    notes = warnings if warnings is not None else []
    rng = random.Random(seed) if seed is not None else None
    doc = new_terrain(cfg)
    if is_gaea3(doc):  # retired Gaea 2 node types -> their Gaea 3 replacements
        table = templates.nodes if isinstance(templates, Templates) else templates
        color_dir = (cfg or get_config()).gaea_path / "Resources" / "Color"
        spec, rewritten = g3compat.rewrite_spec(spec, table, color_dir)
        notes += rewritten
    ids: dict[str, int] = {}
    kinds: dict[str, NodeTemplate] = {}

    def ref(key: str) -> int:
        if key not in ids:
            raise GaeaError("unknown_spec_node", f"The spec has no node {key!r}", "ids: " + ", ".join(ids))
        return ids[key]

    for item in spec.get("nodes", ()):
        template = lookup_template(templates, item["type"])
        if item["id"] in ids:
            raise GaeaError("duplicate_spec_node", f"Node id {item['id']!r} is used twice", "rename one")
        node, more = create_node(doc, template, item.get("params"), name=item.get("name"), rng=rng)
        notes.extend(more)
        ids[item["id"]] = node["Id"]
        kinds[item["id"]] = template
    for edge in spec.get("edges", ()):
        to_port = edge.get("to_port", "In")
        connect(doc, ref(edge["from"]), ref(edge["to"]), edge.get("from_port", "Out"), to_port)
        kind = kinds[edge["to"]]
        if to_port.lower() == "mask" and "Mask" not in kind.port_names and kind.name not in MASK_PORT_SEEN:
            notes.append(
                f"{kind.name}.Mask: no Gaea-saved {kind.name} has a Mask input (saved on: "
                + ", ".join(MASK_PORT_SEEN)
                + "); check it in Gaea"
            )
    full = templates if isinstance(templates, Templates) else None
    marks: dict[str, dict[str, Any]] = {}
    for export in spec.get("exports", ()):  # one mark per node; entries for one node add up
        ref(export["node"])
        mark = marks.setdefault(export["node"], {"ports": []})
        ports = export.get("ports") or export.get("port") or "primary"
        mark["ports"] += [ports] if isinstance(ports, str) else list(ports)
        for key in ("filename", "format", "intent"):
            if export.get(key) is None:
                continue
            if key in mark and mark[key] != export[key]:
                notes.append(
                    f"export of {export['node']}: one {key} per node; kept {mark[key]!r} "
                    f"(files are <filename>_<Port>; use an Export node for another {key})"
                )
            mark.setdefault(key, export[key])
    for key, mark in marks.items():
        node = get_node(doc, ids[key])
        if "all" in mark["ports"]:
            ports = "all"
        else:
            ports = [primary_port(node, "Out") if p == "primary" else p for p in mark["ports"]]
        features.export_node(
            doc,
            ids[key],
            mark.get("filename"),
            mark.get("format", "EXR"),
            list(dict.fromkeys(ports)) if ports != "all" else "all",
            mark.get("intent"),
            full,
        )
    if spec.get("width_m") is not None or spec.get("relief_m") is not None:
        asset(doc)["Terrain"].update(scale.dimensions(spec.get("width_m"), spec.get("relief_m")))
    if spec.get("resolution") is not None:
        features.set_resolution(doc, int(spec["resolution"]))
    for variable in spec.get("variables", ()):
        features.add_variable(
            doc,
            variable["name"],
            variable.get("type", "Float"),
            variable["value"],
            minimum=variable.get("min"),
            maximum=variable.get("max"),
            choices=variable.get("choices"),
        )
        for target in variable.get("bind", ()):
            node_key, _, param = str(target).partition(".")
            if not param:
                raise GaeaError("bad_binding", f"{target!r} is not node.Param", 'use e.g. "m.Seed"')
            features.bind(doc, ref(node_key), param, variable["name"], full)
    auto_layout(doc)
    return doc


def _plain(value: Any) -> Any:
    """A saved parameter value in the form a spec takes: ``{X, Y}`` → ``[x, y]``, a colour → ``[r, g, b]``."""
    if isinstance(value, dict):
        keys = {k for k in value if not k.startswith("$")}
        if keys <= {"X", "Y"}:
            return [value.get("X", 0.0), value.get("Y", 0.0)]
        if keys <= {"R", "G", "B"}:
            return [value.get("R", 0.0), value.get("G", 0.0), value.get("B", 0.0)]
    return value


def to_spec(
    doc: dict[str, Any],
    templates: Templates | Mapping[str, NodeTemplate],
    name: str,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """The GraphSpec that rebuilds this graph with ``from_spec`` (``files save_as_preset``).

    Kept: nodes with their settable parameters, wires, export marks, resolution, variables and
    bindings. Everything a spec cannot say (modifiers, groups, notes, regions, bypass …) is named in
    ``warnings``.
    """
    from .params import coerce, param_info
    from .views import flow_order, node_params

    notes = warnings if warnings is not None else []
    table = nodes(doc)
    part = asset(doc)
    key = {node_id: f"n{node_id}" for node_id in flow_order(doc)}
    spec_nodes: list[dict[str, Any]] = []
    skipped: list[str] = []
    for node_id in flow_order(doc):
        node = table[str(node_id)]
        kind = node_kind(node)
        template = lookup_template(templates, kind)
        params: dict[str, Any] = {}
        for param, value in node_params(node).items():
            if param == "PortCount":
                continue  # grows with the wires (Combine) and the layers (Mixer)
            plain = _plain(value)
            try:
                coerce(param_info(template, param), plain, kind)
            except GaeaError:
                skipped.append(f"{kind}.{param}")
                continue
            params[param] = plain
        if kind == "Mixer":
            skipped = [name for name in skipped if not name.startswith("Mixer.Layer")]
            if mixer_layers(node) > MAX_MIXER_LAYERS:
                notes.append(f"Mixer {node_id}: only the first {MAX_MIXER_LAYERS} layers are kept")
            for index in range(1, min(mixer_layers(node), MAX_MIXER_LAYERS) + 1):
                layer = node.get(f"Layer{index}", {})
                params[f"Layer{index}"] = {
                    "Range": [0.0, 0.0],
                    "Order": 0,
                    **{k: _plain(v) for k, v in layer.items() if k in MIXER_LAYER_TYPES},
                }
        item: dict[str, Any] = {"id": key[node_id], "type": kind, "params": params}
        if node.get("Name") not in (None, kind):
            item["name"] = node["Name"]
        spec_nodes.append(item)
        if node.get("Modifiers", {}).get("$values"):
            notes.append(f"{kind} {node_id}: modifiers are not kept")
        if node.get("StateOverride") == "Bypassed":
            notes.append(f"{kind} {node_id}: bypass is not kept")
    if skipped:
        notes.append("parameters not kept (not settable): " + ", ".join(sorted(set(skipped))[:8]))
    spec: dict[str, Any] = {"name": name, "nodes": spec_nodes}
    physical = scale.read(doc)
    if physical["width_m"] is not None or physical["relief_m"] is not None:
        if issue := scale.check(doc):
            notes.append(f"terrain scale not kept: {issue}")
        else:
            spec.update(width_m=physical["width_m"], relief_m=physical["relief_m"])
    resolution = build_resolution(part)
    if resolution:
        spec["resolution"] = int(resolution)
    spec["edges"] = []
    for a, from_port, b, to_port in edges(doc):
        if a not in key or b not in key:
            continue
        ends = [
            MIXER_PORT.match(port) if node_kind(table[str(node_id)]) == "Mixer" else None
            for node_id, port in ((a, from_port), (b, to_port))
        ]
        if any(found and int(found.group(2)) > MAX_MIXER_LAYERS for found in ends):
            notes.append(f"wire {a}.{from_port} -> {b}.{to_port} is not kept (Mixer layer too high)")
            continue
        spec["edges"].append({"from": key[a], "to": key[b], "from_port": from_port, "to_port": to_port})
    marks = []
    for node, save, ports in exports(doc):
        if not ports:
            continue
        fmt = formats.name(save.get("Format", "EXR"), formats.g3_node(node))
        mark = {"node": key[node["Id"]], "ports": ports, "format": fmt}
        if save.get("Filename"):
            mark["filename"] = save["Filename"]
        if node.get("RenderIntentOverride"):
            mark["intent"] = node["RenderIntentOverride"]
        if not save.get("IsEnabled", True):
            notes.append(f"export of {node.get('Name')}: it was switched off; the preset switches it on")
        marks.append(mark)
    if marks:
        spec["exports"] = marks
    auto = part.get("Automation", {})
    bound: dict[str, list[str]] = {}
    for binding in auto.get("Bindings", {}).get("$values", []):
        if binding.get("Node") in key:
            bound.setdefault(binding["Variable"], []).append(f"{key[binding['Node']]}.{binding['Property']}")
    variables = []
    for var_name, item in auto.get("Variables", {}).items():
        kind = item.get("Type", "Text")
        value = _plain(item.get("Value"))
        entry: dict[str, Any] = {
            "name": var_name,
            "type": kind,
            "value": int(value) if kind == "Int" else value,
        }
        for source, target in (("Min", "min"), ("Max", "max")):
            if item.get(source) is not None:
                entry[target] = item[source]
        if kind == "Choice":
            entry["choices"] = list(item.get("ExtraData", {}).get("$values", []))
        if bound.get(var_name):
            entry["bind"] = bound[var_name]
        variables.append(entry)
    if variables:
        spec["variables"] = variables
    terrain = part.get("Terrain", {})
    for label, count in (
        ("groups", len(terrain.get("Groups", {}))),
        ("notes", len(terrain.get("Notes", {}))),
        ("regions", len(terrain.get("Regions", {}).get("$values", []))),
    ):
        if count:
            notes.append(f"{count} {label} are not kept")
    return spec
