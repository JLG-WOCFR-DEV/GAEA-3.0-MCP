"""Graph features beyond nodes and wires: one function per feature, each with a capture as proof.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

Every shape here was seen in a Gaea-saved file and rebuilt byte for byte in the author's tests:
the parent capture plus the function gives the child capture. The functions change the in-memory
document only; nothing is written and nothing is validated here.

Rules that hold for all of them (seen in the captures):
- A value that equals Gaea's default is not written: ``Order`` 0, a zero ``X``/``Y``/``R``/``G``/``B``.
- Node keys keep Gaea's order: parameters, then the ``node_tail`` keys of the templates.
"""

from __future__ import annotations

import copy
import random
from collections.abc import Mapping, Sequence
from typing import Any

from . import builddef as bd
from . import formats
from .errors import GaeaError
from .graph import _reorder, add_node, connect, find_port, get_node, set_param
from .serializer import f32
from .skeleton import asset, nodes
from .templates import Templates, get_templates

BYPASSED = "Bypassed"
NODE_SIZES = ("Standard", "Small", "Compact")  # values of "NodeSize" seen in Gaea-saved files
RENDER_INTENTS = ("Heightfield", "Mask", "Color")  # values of "RenderIntentOverride" seen
PORT_KEYS = ("Name", "DisplayName", "Type", "Record", "IsExporting", "Parent", "PortalState")
SAVE_KEYS = ("Node", "Filename", "Format", "IsEnabled", "DisabledInProfiles")
VARIABLE_KEYS = ("Order", "Name", "Value", "Type", "ExtraData", "Min", "Max", "Default")
VARIABLE_TYPES = ("Int", "Float", "Bool", "Choice", "Text", "Color")
STRING_LIST = (
    "System.Collections.Generic.List`1[[System.String, System.Private.CoreLib]], System.Private.CoreLib"
)
COLOR_TYPE = "QuadSpinner.Gaea.Engine.Fx.Color, Gaea.Engine"
CHOKEPOINT_STEP = 280.0  # Gaea places a chokepoint this far to the right of its source node
MIN_REGION_RESOLUTION = 4096
EXPORT_FORMATS = (  # the Format enum of the Export node in Nodes.json; EXR and PNG16 seen in saved files
    "GaeaRaw",
    "HalfRaw",
    "HalfRaw16",
    "UshortRaw",
    "UshortRaw16",
    "FloatRaw",
    "FloatRaw32",
    "JPEG",
    "PNG8",
    "PNG16",
    "PNG64",
    "TIFF8",
    "TIFF16",
    "TIFF32",
    "EXR",
)


# -- helpers ---------------------------------------------------------------------------------------


def _sort_tail(node: dict[str, Any], templates: Templates) -> None:
    """Put a node's keys from ``Id`` on into Gaea's order; the parameters before ``Id`` stay as they are."""
    keys = list(node)
    cut = keys.index("Id")
    rank = {key: index - len(keys) for index, key in enumerate(keys[:cut])}
    _reorder(node, lambda k: rank[k] if k in rank else templates.tail_rank(k))


def _set_tail(doc: dict[str, Any], node_id: int, key: str, value: Any, templates: Templates | None) -> None:
    node = get_node(doc, node_id)
    if value is None:
        node.pop(key, None)
        return
    node[key] = value
    _sort_tail(node, templates or get_templates())


def _without_zeros(**parts: float) -> dict[str, float]:
    """``X``/``Y``/``R``/``G``/``B`` objects: Gaea leaves out a component that is 0."""
    return {key: float(value) for key, value in parts.items() if value}


def new_id(doc: dict[str, Any], rng: random.Random | None = None) -> int:
    """An unused 3-digit id (nodes, groups and notes share one number space in Gaea's files)."""
    terrain = asset(doc)["Terrain"]
    used = {int(k) for part in ("Nodes", "Groups", "Notes") for k in terrain.get(part, {})}
    free = [n for n in range(100, 1000) if n not in used]
    if not free:
        return max(used) + 1
    return (rng or random).choice(free)


def _variables(doc: dict[str, Any]) -> dict[str, Any]:
    return asset(doc)["Automation"]["Variables"]


def _variable(doc: dict[str, Any], name: str) -> dict[str, Any]:
    found = _variables(doc).get(name)
    if found is None:
        raise GaeaError("unknown_variable", f"No variable {name!r}", "known: " + ", ".join(_variables(doc)))
    return found


# -- node state ------------------------------------------------------------------------------------


def set_bypass(
    doc: dict[str, Any], node_id: int, on: bool = True, templates: Templates | None = None
) -> None:
    """Bypass a node (GUI: B). Capture 01_bypass: ``"StateOverride": "Bypassed"`` after ``Position``."""
    _set_tail(doc, node_id, "StateOverride", BYPASSED if on else None, templates)


def rename_node(doc: dict[str, Any], node_id: int, name: str) -> None:
    """Rename a node (GUI: F2). Capture 11_rename: only ``Name`` changes, the export file name stays."""
    if not name.strip():
        raise GaeaError("bad_name", "A node name cannot be empty", "pass a name")
    get_node(doc, node_id)["Name"] = name


def set_node_size(
    doc: dict[str, Any], node_id: int, size: str | None, templates: Templates | None = None
) -> None:
    """Node shape (GUI: F11). Capture 11b_shape: ``"NodeSize": "Small"`` after ``Name``; None removes it."""
    if size is not None and size not in NODE_SIZES:
        raise GaeaError("bad_node_size", f"Unknown node size {size!r}", "use: " + ", ".join(NODE_SIZES))
    _set_tail(doc, node_id, "NodeSize", size, templates)


def set_render_intent(
    doc: dict[str, Any], node_id: int, intent: str | None, templates: Templates | None = None
) -> None:
    """Render intent (node menu > Render Intent). Capture 20_render_intent: ``"Mask"`` on Erosion2.

    Gaea also sets it by itself on a node fed from Erosion2's Flow port (captures 09, 14b).
    """
    if intent is not None and intent not in RENDER_INTENTS:
        raise GaeaError(
            "bad_intent", f"Unknown render intent {intent!r}", "use: " + ", ".join(RENDER_INTENTS)
        )
    _set_tail(doc, node_id, "RenderIntentOverride", intent, templates)


def add_bookmark(doc: dict[str, Any], node_id: int) -> None:
    """Bookmark a node. Capture 13_bookmark: the node Id is appended to ``State.NodeBookmarks``."""
    get_node(doc, node_id)
    marks = asset(doc)["State"]["NodeBookmarks"]["$values"]
    if node_id not in marks:
        marks.append(node_id)


def set_port_export(doc: dict[str, Any], node_id: int, port: str, on: bool) -> None:
    """Switch the export of one output port of a marked node on or off.

    Capture 18_export_ports (Build Settings > Nodes > Primary Only): the ports that are not exported
    have no ``IsExporting`` key; ``SaveDefinition`` is unchanged.
    """
    found = find_port(get_node(doc, node_id), port, "Out")
    if on:
        found["IsExporting"] = True
        _reorder(found, PORT_KEYS.index)
    else:
        found.pop("IsExporting", None)


def set_export_format(doc: dict[str, Any], node_id: int, fmt: str) -> None:
    """Change the file format of an export mark. Capture 19_export_format: only ``Format`` changes."""
    save = get_node(doc, node_id).get("SaveDefinition")
    if save is None:
        raise GaeaError("not_marked", f"Node {node_id} has no export mark", "mark it for export first")
    if fmt not in EXPORT_FORMATS:
        raise GaeaError("bad_format", f"Unknown export format {fmt!r}", "use: " + ", ".join(EXPORT_FORMATS))
    save["Format"] = formats.stored(doc, fmt)


def export_node(
    doc: dict[str, Any],
    node_id: int,
    filename: str | None = None,
    fmt: str = "EXR",
    ports: str | Sequence[str] = "primary",
    intent: str | None = None,
    templates: Templates | None = None,
) -> list[str]:
    """Mark a node for export and choose the ports that are written; returns the exported port names.

    The captured shapes only: the mark is F3's ``SaveDefinition`` (00_baseline), the format is its
    ``Format`` (19_export_format), a port that is not written has no ``IsExporting`` (18_export_ports)
    and the render intent is ``RenderIntentOverride`` (20_render_intent). Swarm writes one file per
    exported port, ``<Filename>_<Port>.<ext>``. ``ports``: "primary" (Gaea's Primary Only), "all"
    (what F3 gives) or port names.
    """
    templates = templates or get_templates()
    node = get_node(doc, node_id)
    if fmt not in EXPORT_FORMATS:
        raise GaeaError("bad_format", f"Unknown export format {fmt!r}", "use: " + ", ".join(EXPORT_FORMATS))
    outs = [p for p in node["Ports"]["$values"] if "Out" in p["Type"]]
    if isinstance(ports, str):
        if ports not in ("primary", "all"):
            ports = [ports]
    if ports == "all":
        wanted = [p["Name"] for p in outs]
    elif ports == "primary":
        wanted = [p["Name"] for p in outs if p["Type"].startswith("Primary")] or [outs[0]["Name"]]
    else:
        wanted = [find_port(node, name, "Out")["Name"] for name in ports]
    node["SaveDefinition"] = {
        "Node": node_id,
        "Filename": filename or node["Name"],
        "Format": formats.stored(doc, fmt),
        "IsEnabled": True,
        "DisabledInProfiles": {"$values": []},
    }
    _sort_tail(node, templates)
    for port in outs:
        set_port_export(doc, node_id, port["Name"], port["Name"] in wanted)
    if intent is not None:
        set_render_intent(doc, node_id, intent, templates)
    return wanted


def set_export_enabled(doc: dict[str, Any], node_id: int, enabled: bool) -> None:
    """Switch an existing export mark on or off without deleting it.

    Capture 08_profile holds the "off" shape: ``SaveDefinition`` has no ``IsEnabled`` and the node's
    output ports have no ``IsExporting``. Every other capture holds the "on" shape.
    """
    node = get_node(doc, node_id)
    save = node.get("SaveDefinition")
    if save is None:
        raise GaeaError("not_marked", f"Node {node_id} has no export mark", "mark it for export first")
    for port in node["Ports"]["$values"]:
        if "Out" in port["Type"]:
            if enabled:
                port["IsExporting"] = True
                _reorder(port, PORT_KEYS.index)
            else:
                port.pop("IsExporting", None)
    if enabled:
        save["IsEnabled"] = True
        _reorder(save, SAVE_KEYS.index)
    else:
        save.pop("IsEnabled", None)


# -- groups and notes ------------------------------------------------------------------------------


def add_group(
    doc: dict[str, Any],
    name: str,
    node_ids: Sequence[int],
    color: str = "Gray",
    group_id: int | None = None,
    position: tuple[float, float] | None = None,
    size: tuple[float, float] | None = None,
) -> int:
    """Group nodes. Captures 02_group, 02b_group: ``Terrain.Groups["<Id>"]``.

    Without ``position``/``size`` the box is put around the children the way both captures show it for
    one row of nodes: 20 left and 40 above the top-left node, 280 wider and 270 taller than the spread
    of the node positions.
    """
    if not node_ids:
        raise GaeaError("empty_group", "A group needs at least one node", "pass node ids")
    spots = [get_node(doc, n)["Position"] for n in node_ids]
    left, top = min(p["X"] for p in spots), min(p["Y"] for p in spots)
    if position is None:
        position = (f32(left - 20.0), f32(top - 40.0))
    if size is None:
        size = (
            f32(max(p["X"] for p in spots) - left + 280.0),
            f32(max(p["Y"] for p in spots) - top + 270.0),
        )
    groups = asset(doc)["Terrain"]["Groups"]
    group_id = new_id(doc) if group_id is None else group_id
    if str(group_id) in groups:
        raise GaeaError("duplicate_id", f"Group id {group_id} is already used", "omit the id")
    groups[str(group_id)] = {
        "Id": group_id,
        "Name": name,
        "Color": color,
        "Children": {"$values": [int(n) for n in node_ids]},
        "Position": {"X": float(position[0]), "Y": float(position[1])},
        "Size": {"X": float(size[0]), "Y": float(size[1])},
    }
    return group_id


def edit_group(doc: dict[str, Any], group_id: int, name: str | None = None, color: str | None = None) -> None:
    """Rename or recolour a group (capture 02b_group: ``Name``, ``Color``)."""
    group = asset(doc)["Terrain"]["Groups"].get(str(group_id))
    if group is None:
        raise GaeaError("unknown_group", f"No group with id {group_id}", "use inspect summary for the ids")
    if name is not None:
        group["Name"] = name
    if color is not None:
        group["Color"] = color


def add_note(
    doc: dict[str, Any],
    text: str,
    position: tuple[float, float],
    size: tuple[float, float] = (200.0, 200.0),
    color: str = "Gray",
    name: str = "Note",
    note_id: int | None = None,
) -> int:
    """Add a note. Capture 03_note: ``Terrain.Notes["<Id>"]`` with the text in ``Markdown``."""
    notes = asset(doc)["Terrain"]["Notes"]
    note_id = new_id(doc) if note_id is None else note_id
    if str(note_id) in notes:
        raise GaeaError("duplicate_id", f"Note id {note_id} is already used", "omit the id")
    notes[str(note_id)] = {
        "Id": note_id,
        "Name": name,
        "Markdown": text,
        "Color": color,
        "Position": {"X": float(position[0]), "Y": float(position[1])},
        "Size": {"X": float(size[0]), "Y": float(size[1])},
        "Type": "OnlyText",
    }
    return note_id


# -- modifiers -------------------------------------------------------------------------------------


def _number_modifiers(stack: list[dict[str, Any]]) -> None:
    """``Order`` is the position in the stack; Gaea leaves it out for the first modifier (0)."""
    for index, modifier in enumerate(stack):
        modifier.pop("Order", None)
        if index:
            modifier["Order"] = index


def add_modifier(
    doc: dict[str, Any],
    node_id: int,
    kind: str,
    params: Mapping[str, Any] | None = None,
    templates: Templates | None = None,
) -> None:
    """Append a modifier to a node's stack (GUI: M). Capture 04_modifiers.

    ``kind`` is the JSON type name (``Clamp``, ``Slope``, ``Warp`` …), not the GUI name.
    """
    template = (templates or get_templates()).modifier(kind)
    node = get_node(doc, node_id)
    modifier: dict[str, Any] = {"$type": template.json_type}
    for name, value in (params or {}).items():
        key = template.key(name)
        if key is None:
            raise GaeaError(
                "unknown_param",
                f"Modifier {template.name} has no saved parameter {name!r}",
                "known: " + (", ".join(template.param_keys) or "none"),
            )
        modifier[key] = value
    modifier["Name"] = template.name
    modifier["Parent"] = node
    if template.has_ui:
        modifier["HasUI"] = True
    modifier["Intrinsic"] = True
    _reorder(modifier, lambda k: -1 if k == "$type" else template.order(k))
    stack = node["Modifiers"]["$values"]
    stack.append(modifier)
    _number_modifiers(stack)


def order_modifiers(doc: dict[str, Any], node_id: int, order: Sequence[int]) -> None:
    """Reorder a node's modifier stack; ``order`` lists the current positions in their new order.

    Capture 04b_modifiers: the array is reordered and ``Order`` renumbered.
    """
    stack = get_node(doc, node_id)["Modifiers"]["$values"]
    if sorted(order) != list(range(len(stack))):
        raise GaeaError("bad_order", f"order must hold 0..{len(stack) - 1} once each", "list every position")
    stack[:] = [stack[i] for i in order]
    _number_modifiers(stack)


# -- automation ------------------------------------------------------------------------------------


def set_expression(
    doc: dict[str, Any], node_id: int, key: str, text: str, templates: Templates | None = None
) -> None:
    """Put an expression on a node parameter. Capture 05_expression: ``Automation.Expressions``.

    The key is ``"<node Id>_<JSON key>"`` and the value is the expression text. The node itself gets no
    value for that parameter. Gaea's editor stores the text with a trailing line break (``"0.4*2\\r\\n"``).
    """
    node = get_node(doc, node_id)
    kind = node["$type"].split(",")[0].rsplit(".", 1)[-1]
    real = (templates or get_templates()).node(kind).key(key)
    if real is None:
        raise GaeaError(
            "unknown_param", f"{kind} has no saved parameter {key!r}", "use catalog describe_node"
        )
    asset(doc)["Automation"]["Expressions"][f"{node_id}_{real}"] = text


def add_variable(
    doc: dict[str, Any],
    name: str,
    kind: str,
    value: Any,
    minimum: float | None = None,
    maximum: float | None = None,
    default: Any = None,
    choices: Sequence[str] | None = None,
    order: int | None = None,
) -> None:
    """Add a variable (Vars tab). Capture 06_variables holds one of each type.

    ``Order`` is the row in the Vars tab (left out when 0); by default the next free row. It is not the
    position in the file: the capture's first entry has ``Order`` 1. A Text variable has no ``Type`` key
    and carries ``"ExtraData": "0"``. An Int ``Value`` is written the way Gaea's Vars tab writes it, as
    a whole number with a decimal point (``7.0``), while ``Min``, ``Max`` and ``Default`` are integers.
    Gaea itself turns the ``7.0`` into ``7`` the next time it loads and saves the file (``settle_variables``).
    """
    table = _variables(doc)
    if kind not in VARIABLE_TYPES:
        raise GaeaError(
            "bad_variable_type", f"Unknown variable type {kind!r}", "use: " + ", ".join(VARIABLE_TYPES)
        )
    if not name or name in table:
        raise GaeaError("bad_variable_name", f"Variable name {name!r} is empty or already used", "rename it")
    item: dict[str, Any] = {"Name": name}
    order = len(table) if order is None else order
    if order:
        item["Order"] = int(order)
    if kind == "Int":
        item.update(Value=float(int(value)), Type=kind)
        if minimum is not None:
            item["Min"] = int(minimum)
        if maximum is not None:
            item["Max"] = int(maximum)
        item["Default"] = int(default or 0)
    elif kind == "Float":
        item.update(Value=float(value), Type=kind)
        if minimum is not None:
            item["Min"] = float(minimum)
        if maximum is not None:
            item["Max"] = float(maximum)
        item["Default"] = float(default or 0.0)
    elif kind == "Bool":
        item.update(Value=bool(value), Type=kind, Default=bool(default))
    elif kind == "Choice":
        if not choices or not 0 <= int(value) < len(choices):
            raise GaeaError("bad_choice", "A Choice needs choices and an index into them", "pass choices")
        item.update(Value=int(value), Type=kind, ExtraData={"$type": STRING_LIST, "$values": list(choices)})
    elif kind == "Text":
        item.update(Value=str(value), ExtraData="0")
    else:  # Color
        red, green, blue = value
        item.update(Value={"$type": COLOR_TYPE, **_without_zeros(R=red, G=green, B=blue)}, Type=kind)
    _reorder(item, VARIABLE_KEYS.index)
    table[name] = item


def set_variable(doc: dict[str, Any], name: str, value: Any) -> None:
    """Change a variable's value the way the Vars tab stores it (an Int as ``7.0``, see add_variable)."""
    item = _variable(doc, name)
    kind = item.get("Type", "Text")
    if kind == "Int":
        item["Value"] = float(int(value))
    elif kind == "Choice":
        item["Value"] = int(value)
    elif kind == "Float":
        item["Value"] = float(value)
    elif kind == "Bool":
        item["Value"] = bool(value)
    elif kind == "Text":
        item["Value"] = str(value)
    else:
        red, green, blue = value
        item["Value"] = {"$type": COLOR_TYPE, **_without_zeros(R=red, G=green, B=blue)}


def settle_variables(doc: dict[str, Any]) -> None:
    """What a load and save in Gaea does to the variables: an Int ``Value`` of ``7.0`` becomes ``7``.

    Captures 07_binding and 15_var_node (both made by opening 06_variables) show it.
    """
    for item in _variables(doc).values():
        if item.get("Type") == "Int":
            item["Value"] = int(item["Value"])


def bind(
    doc: dict[str, Any], node_id: int, key: str, variable: str, templates: Templates | None = None
) -> None:
    """Bind a node parameter to a variable. Capture 07_binding.

    A ``{Node, Property, Variable}`` entry is appended to ``Automation.Bindings`` and the node's
    parameter is written with the variable's current value.
    """
    node = get_node(doc, node_id)
    kind = node["$type"].split(",")[0].rsplit(".", 1)[-1]
    template = (templates or get_templates()).node(kind)
    item = _variable(doc, variable)
    value = item["Value"]
    if isinstance(value, dict | str):
        raise GaeaError("bad_binding", f"Variable {variable!r} is not a number or a switch", "bind a number")
    if item.get("Type") == "Int":
        value = int(value)  # the node parameter is a JSON integer even while the variable holds 7.0
    real = set_param(doc, node_id, template, key, value)
    bindings = asset(doc)["Automation"]["Bindings"]["$values"]
    bindings[:] = [b for b in bindings if not (b["Node"] == node_id and b["Property"] == real)]
    bindings.append({"Node": node_id, "Property": real, "Variable": variable})


# -- build settings --------------------------------------------------------------------------------


def set_resolution(doc: dict[str, Any], resolution: int) -> None:
    """Change the build resolution the way the Build Settings dialog saves it.

    Captures 12a_res4096 (4096) and 08_profile (512): ``Resolution`` and ``BucketResolution`` take the
    value, ``TileResolution`` becomes ``min(1024, resolution / 2)``, ``NumberOfTiles`` their ratio, and
    an empty ``PostBuildScript`` appears before ``ColorSpace``.
    """
    if resolution < 512 or resolution & (resolution - 1):
        raise GaeaError(
            "bad_resolution", f"{resolution} is not a power of two from 512 up", "use 1024, 2048 …"
        )
    build = asset(doc)["BuildDefinition"]
    tile = min(1024, resolution // 2)
    bd.put(
        build,
        Resolution=resolution,
        BucketResolution=resolution,
        TileResolution=tile,
        NumberOfTiles=resolution // tile,
    )
    if not bd.nested(build) and "PostBuildScript" not in build:  # Gaea 2 only (captures 12a, 08)
        items = list(build.items())
        cut = next((i for i, (k, _) in enumerate(items) if k in ("ColorSpace", "OpenFolder")), len(items))
        items.insert(cut, ("PostBuildScript", ""))
        build.clear()
        build.update(items)


ORGANIZE_FILES = ("NodeSubFolder", "None")  # NodeSubFolder: every saved file; None: Swarm loads it
MIN_TILE = 256  # the smallest TileResolution in a saved file (512 px: 2 tiles of 256)


def set_tiles(doc: dict[str, Any], tiles: int) -> None:
    """Set the number of tiles per side: ``NumberOfTiles`` = tiles, ``TileResolution`` = resolution / tiles.

    The saved files only hold what the dialog works out itself (``set_resolution``); the relation
    tiles x tile resolution = resolution holds in all of them and is kept here.
    """
    build = asset(doc)["BuildDefinition"]
    resolution = bd.get(build, "Resolution")
    if tiles < 1 or tiles & (tiles - 1) or resolution // tiles < MIN_TILE:
        raise GaeaError(
            "bad_tiles",
            f"{tiles} tiles do not fit {resolution} px",
            f"use a power of two up to {resolution // MIN_TILE}",
        )
    bd.put(build, TileResolution=resolution // tiles, NumberOfTiles=tiles)


def set_organize(doc: dict[str, Any], value: str) -> None:
    """``OrganizeFiles``: ``NodeSubFolder`` is in every saved file; Swarm also loads ``None``."""
    if value not in ORGANIZE_FILES:
        raise GaeaError("bad_organisation", f"Unknown value {value!r}", "use: " + ", ".join(ORGANIZE_FILES))
    bd.put(asset(doc)["BuildDefinition"], OrganizeFiles=value)


def save_profile(doc: dict[str, Any], name: str) -> bool:
    """``add_profile``, or refresh the snapshot of an existing profile; True when it existed."""
    profiles = asset(doc).setdefault("BuildProfiles", {})
    if not name:
        raise GaeaError("bad_profile_name", "A profile name cannot be empty", "pass a name")
    existed = name in profiles
    profiles[name] = copy.deepcopy(asset(doc)["BuildDefinition"])
    return existed


def apply_profile(doc: dict[str, Any], name: str) -> None:
    """Make a profile the current build settings: the reverse copy of ``add_profile`` (capture 08_profile)."""
    profiles = asset(doc).get("BuildProfiles", {})
    if name not in profiles:
        raise GaeaError(
            "unknown_profile", f"No build profile {name!r}", "known: " + (", ".join(profiles) or "none")
        )
    build = asset(doc)["BuildDefinition"]
    build.clear()
    build.update(copy.deepcopy(profiles[name]))


def next_region_name(doc: dict[str, Any]) -> str:
    """Gaea's own names: ``Region 001``, ``Region 002`` … (capture 12_region)."""
    regions = asset(doc)["Terrain"].get("Regions", {}).get("$values", [])
    taken = {r["Name"] for r in regions}
    return next(f"Region {n:03d}" for n in range(1, 1000) if f"Region {n:03d}" not in taken)


def remove_region(doc: dict[str, Any], name: str) -> None:
    """Take a region out of ``Terrain.Regions`` (12_region without its region is 12a_res4096)."""
    regions = asset(doc)["Terrain"].get("Regions", {}).get("$values", [])
    found = [r for r in regions if r["Name"] == name]
    if not found:
        raise GaeaError(
            "unknown_region",
            f"No region {name!r}",
            "known: " + (", ".join(r["Name"] for r in regions) or "none"),
        )
    regions[:] = [r for r in regions if r["Name"] != name]


def add_profile(doc: dict[str, Any], name: str) -> None:
    """Save the current build settings as a profile. Capture 08_profile.

    ``BuildProfiles["<name>"]`` is a copy of ``BuildDefinition`` (same keys, same order). Gaea 3: the
    same copy of the nested settings (no Gaea 3 file with a profile was available to confirm it).
    """
    profiles = asset(doc).setdefault("BuildProfiles", {})
    if not name or name in profiles:
        raise GaeaError("bad_profile_name", f"Profile name {name!r} is empty or already used", "rename it")
    profiles[name] = copy.deepcopy(asset(doc)["BuildDefinition"])


def add_region(
    doc: dict[str, Any],
    name: str,
    color: tuple[float, float, float],
    size: int,
    width: float,
    x: float = 0.0,
    y: float = 0.0,
    blend: float = 0.25,
) -> None:
    """Add a build region. Capture 12_region (``Region 001`` at 0, 0 on a 4096 terrain).

    ``Size`` is the region's size in pixels and ``WorldWidth`` the build resolution; a position of 0 is
    left out. The capture has ``Size`` 2048 with ``ProportionateWidth`` 0.25 (the GUI shows
    "2048 (0.25)"); how the two follow from each other is not known from one capture, so both are
    arguments. Gaea's GUI only offers regions from 4096 up.
    """
    resolution = bd.resolution(doc)
    if resolution < MIN_REGION_RESOLUTION:
        raise GaeaError(
            "resolution_too_low", f"Regions need {MIN_REGION_RESOLUTION} or more", "raise it first"
        )
    regions = asset(doc)["Terrain"].setdefault("Regions", {"$values": []})["$values"]
    if any(r["Name"] == name for r in regions):
        raise GaeaError("duplicate_region", f"Region {name!r} exists", "rename it")
    red, green, blue = color
    regions.append(
        {
            "Name": name,
            "Color": _without_zeros(R=red, G=green, B=blue),
            "ProportionatePosition": _without_zeros(X=x, Y=y),
            "ProportionateWidth": float(width),
            "Size": int(size),
            "Blend": float(blend),
            "WorldWidth": resolution,
        }
    )


def edit_region(
    doc: dict[str, Any],
    name: str,
    new_name: str | None = None,
    color: tuple[float, float, float] | None = None,
) -> None:
    """Rename or recolour a region (capture 12c_region_edit)."""
    regions = asset(doc)["Terrain"].get("Regions", {}).get("$values", [])
    region = next((r for r in regions if r["Name"] == name), None)
    if region is None:
        raise GaeaError(
            "unknown_region", f"No region {name!r}", "known: " + ", ".join(r["Name"] for r in regions)
        )
    if new_name is not None:
        if not new_name.strip() or any(r["Name"] == new_name for r in regions if r is not region):
            raise GaeaError("duplicate_region", f"Region name {new_name!r} is empty or used", "rename it")
        region["Name"] = new_name
    if color is not None:
        region["Color"] = _without_zeros(R=color[0], G=color[1], B=color[2])


# -- wires -----------------------------------------------------------------------------------------


def make_portal(
    doc: dict[str, Any], from_id: int, to_id: int, from_port: str = "Out", to_port: str = "In"
) -> None:
    """Turn a wire into a portal pair. Capture 10_portal.

    The connection record stays; the source port gets ``"PortalState": "Publishing"`` and the target
    port ``"PortalState": "Consuming"`` (last key of the port).
    """
    source = find_port(get_node(doc, from_id), from_port, "Out")
    target = find_port(get_node(doc, to_id), to_port, "In")
    record = target.get("Record")
    if not record or record["From"] != from_id or record["FromPort"] != source["Name"]:
        raise GaeaError(
            "not_connected", f"No wire from {from_id}.{from_port} to {to_id}.{to_port}", "connect first"
        )
    source["PortalState"] = "Publishing"
    target["PortalState"] = "Consuming"
    for port in (source, target):
        _reorder(port, PORT_KEYS.index)


def add_chokepoint(
    doc: dict[str, Any],
    from_id: int,
    from_port: str = "Out",
    node_id: int | None = None,
    render_intent: str | None = None,
    templates: Templates | None = None,
) -> int:
    """Add a Chokepoint node on an output port (GUI: Insert chokepoint). Captures 14, 14b.

    A chokepoint is a small node placed 280 to the right of its source. On Erosion2's Flow port Gaea
    also writes ``"RenderIntentOverride": "Mask"``; pass that as ``render_intent``. Only a port without
    consumers has been captured, so existing wires are not moved here.
    """
    templates = templates or get_templates()
    source = get_node(doc, from_id)
    node = add_node(doc, templates.node("Chokepoint"), node_id=node_id)
    node["Position"] = {"X": f32(source["Position"]["X"] + CHOKEPOINT_STEP), "Y": source["Position"]["Y"]}
    connect(doc, from_id, node["Id"], from_port, "In")
    set_node_size(doc, node["Id"], "Small", templates)
    if render_intent:
        set_render_intent(doc, node["Id"], render_intent, templates)
    return node["Id"]


def retarget(doc: dict[str, Any], old_id: int, new_id_: int) -> None:
    """Give a node another Id everywhere it is used (table key, records, export mark, lists)."""
    table = nodes(doc)
    if str(new_id_) in table and new_id_ != old_id:
        raise GaeaError("duplicate_node_id", f"Node id {new_id_} is already used", "pick a free id")
    items = [(str(new_id_) if k == str(old_id) else k, v) for k, v in table.items()]
    table.clear()
    table.update(items)
    part = asset(doc)
    for node in table.values():
        if node["Id"] == old_id:
            node["Id"] = new_id_
        if node.get("SaveDefinition", {}).get("Node") == old_id:
            node["SaveDefinition"]["Node"] = new_id_
        for port in node["Ports"]["$values"]:
            record = port.get("Record")
            if record:
                record["From"] = new_id_ if record["From"] == old_id else record["From"]
                record["To"] = new_id_ if record["To"] == old_id else record["To"]
    for group in part["Terrain"].get("Groups", {}).values():
        group["Children"]["$values"][:] = [
            new_id_ if n == old_id else n for n in group["Children"]["$values"]
        ]
    marks = part["State"]["NodeBookmarks"]["$values"]
    marks[:] = [new_id_ if n == old_id else n for n in marks]
    for binding in part["Automation"]["Bindings"]["$values"]:
        if binding["Node"] == old_id:
            binding["Node"] = new_id_
    expressions = part["Automation"]["Expressions"]
    renamed = [
        (f"{new_id_}_{k.split('_', 1)[1]}" if k.split("_", 1)[0] == str(old_id) else k, v)
        for k, v in expressions.items()
    ]
    expressions.clear()
    expressions.update(renamed)
    for key in ("SelectedNode", "UnderlayNode"):
        if part["State"].get(key) == old_id:
            part["State"][key] = new_id_
