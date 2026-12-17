"""Node parameters: find the JSON key for a name, check the value's type, keep Gaea's key order.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

Sources: ``data/node_templates.json`` (keys Gaea has saved, with the JSON type it used) and Nodes.json
(GUI names, GUI types, enum values). Facts used:
- an enum is saved as the enum value's GUI name (197 of 197 saved enum values);
- a float is single precision; a range is ``{X, Y}``, a colour ``{R, G, B}``;
- a parameter Gaea has never saved has no proven key. Its "remove the spaces" candidate from
  ``unmapped.json`` is accepted as **unverified**: the caller gets a warning.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .catalog import Node, get_catalog, norm
from .errors import GaeaError
from .g3compat import DISPLAY_NAMES
from .serializer import f32
from .templates import NodeTemplate

NUMERIC = ("float", "int")
GUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
UNSETTABLE = ("byte", "list", "object")  # display fields and structures (Mixer layers, splines)


@dataclass(frozen=True)
class ParamInfo:
    key: str  # JSON key
    verified: bool  # the key was seen in a Gaea-saved file
    type: str  # float | int | bool | enum | str | float2 | color | byte | list | object
    enum: tuple[str, ...] = ()
    gui: str | None = None
    bounds: tuple[float, float] | None = None

    def range_warning(self, value: int | float) -> str | None:
        if self.bounds:
            low, high = self.bounds
            if not low <= value <= high:
                return f"{self.key}={value} outside Gaea's slider range {low:g}..{high:g}"
        return None

    def warning(self, kind: str) -> str | None:
        if self.verified:
            return None
        return f"{kind}.{self.key}: unverified key (never seen in a Gaea-saved file); check it in Gaea"


def _catalog_node(template: NodeTemplate) -> Node | None:
    try:
        nodes = get_catalog().nodes
        return nodes.get(template.name) or nodes.get(DISPLAY_NAMES.get(template.name, ""))
    except GaeaError:
        return None


def param_info(template: NodeTemplate, name: str) -> ParamInfo:
    """Facts about a parameter given by JSON key or GUI name; unknown names raise ``unknown_param``."""
    node = _catalog_node(template)
    key = template.key(name)
    if key is not None:
        facts = template.params.get(key, {})
        gui = facts.get("gui")
        param = node.param(gui) if node and gui else None
        saved, shown = facts.get("json"), facts.get("type")
        kind = saved if saved in NUMERIC and shown in NUMERIC else (shown or saved or "str")
        enums = tuple(facts.get("enum", ())) or (param.enum if param else ())
        bounds = tuple(facts["range"]) if "range" in facts else None
        return ParamInfo(key, True, kind, enums, gui, bounds)
    if choices := template.ambiguous.get(norm(name)):
        raise GaeaError(
            "ambiguous_param", f"{template.name}.{name} has multiple keys", "specify " + " / ".join(choices)
        )
    guess = template.candidates.get(norm(name))
    if guess is not None:
        gui, key = guess
        param = node.param(gui) if node else None
        if param is not None:
            return ParamInfo(key, False, param.type, param.enum, gui)
    known = list(template.param_keys) + [key for _, key in template.candidates.values()]
    raise GaeaError(
        "unknown_param",
        f"{template.name} has no parameter {name!r}",
        "known: " + (", ".join(known) or "none"),
    )


def _number(value: Any) -> bool:
    return (
        isinstance(value, int | float) and not isinstance(value, bool) and abs(value) <= 3.4028234663852886e38
    )


def _parts(value: Any, names: tuple[str, ...]) -> list[float] | None:
    if isinstance(value, dict):
        low = {str(k).lower(): v for k, v in value.items()}
        value = [low.get(n.lower(), 0.0) for n in names] if set(low) <= {n.lower() for n in names} else None
    if isinstance(value, list | tuple) and len(value) == len(names) and all(_number(v) for v in value):
        return [f32(float(v)) for v in value]
    return None


def coerce(info: ParamInfo, value: Any, kind: str = "") -> Any:
    """``value`` in the JSON form Gaea saves for this parameter; ``bad_value`` when it does not fit."""

    def bad(want: str) -> GaeaError:
        return GaeaError("bad_value", f"{kind}.{info.key} needs {want}, got {value!r}", f"pass {want}")

    if info.type == "float":
        if not _number(value):
            raise bad("a number")
        return f32(float(value))
    if info.type == "int":
        if not _number(value) or not -(2**31) <= value < 2**31 or value != int(value):
            raise bad("a 32-bit whole number")
        return int(value)
    if info.type == "bool":
        if not isinstance(value, bool):
            raise bad("true or false")
        return value
    if info.type == "enum":
        if not isinstance(value, str):
            raise bad("one of " + "|".join(info.enum))
        if not info.enum:
            return value
        found = next((e for e in info.enum if norm(e) == norm(value)), None)
        if found is None:
            raise bad("one of " + "|".join(info.enum))
        return found
    if info.type == "str":
        if not isinstance(value, str):
            raise bad("text")
        return value
    if info.type == "guid":  # Gaea 3: a library item by id (Colorize CLUT)
        if not isinstance(value, str) or not GUID.fullmatch(value):
            raise bad("a GUID like 572ca852-da9f-59aa-a81a-bba6d4e36789")
        return value.lower()
    if info.type == "float2":
        parts = _parts(value, ("X", "Y"))
        if parts is None:
            raise bad("[x, y]")
        return {"X": parts[0], "Y": parts[1]}
    if info.type == "color":
        parts = _parts(value, ("R", "G", "B"))
        if parts is None or any(not 0 <= v <= 1 for v in parts):
            raise bad("[r, g, b] with values 0..1")
        return {"R": parts[0], "G": parts[1], "B": parts[2]}
    raise GaeaError("param_not_settable", f"{kind}.{info.key} is a {info.type} value", "set it in Gaea's GUI")


def param_order(template: NodeTemplate) -> list[str]:
    """The node's parameter keys in Gaea's order: saved keys, with the unverified ones slotted in.

    Saved keys keep the harvested order. An unverified key goes right after the nearest earlier GUI
    parameter (Nodes.json order) that has a place, because Gaea writes parameters in GUI order.
    """
    order = list(template.param_keys)
    node = _catalog_node(template)
    if node is None or not template.candidates:
        return order
    previous: str | None = None
    for param in node.params:
        key = template.key(param.name)
        if key is None:
            guess = template.candidates.get(norm(param.name))
            if guess is None:
                continue
            key = guess[1]
            if key not in order:
                order.insert(order.index(previous) + 1 if previous in order else 0, key)
        previous = key
    return order


def node_rank(template: NodeTemplate) -> Callable[[str], float]:
    """Sort rank for a node's keys: ``$type``, parameters, unknown keys, then the keys from ``Id`` on."""
    order = param_order(template)
    rank: dict[str, float] = {key: index for index, key in enumerate(order)}
    tail = [key for key in template.key_order if key not in template.param_keys]
    for index, key in enumerate(tail):
        rank.setdefault(key, len(order) + index)
    for key in ("GraphIndex", "CustomColor", "IgnoreUnderlay", "OverrideResolution", "IsLocked"):
        rank.setdefault(key, rank.get("Ports", len(rank)) - 0.5)
    return lambda key: -1 if key == "$type" else rank.get(key, len(order) - 0.5)
