"""Node and modifier templates, read from ``node_templates.json`` (built by ``gaea_mcp.setup``).

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

Setup combines saved examples and captures with checked templates and Gaea 3 class metadata.

Facts: a node is saved as ``$type``, its non-default parameters, then the keys of
``node_tail`` (``Id``, ``Version``, ``Name``, … ``Ports``, ``Modifiers``). A node type can exist in
several versions with different ports; the template is the highest version.
"""

from __future__ import annotations

import difflib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from ..config import get_config
from .catalog import norm
from .errors import GaeaError

NODE_TYPE = "QuadSpinner.Gaea.Nodes.{name}, Gaea.Nodes"  # Gaea 3 also has "...Nodes.Nodes.V3.{name}"
SUPPORTED_FORMAT = 1


@dataclass(frozen=True)
class NodeTemplate:
    name: str  # "Erosion2"
    json_type: str  # the "$type" string
    version: int | None  # the node's "Version" key, None when Gaea writes none
    key_order: tuple[str, ...]  # parameters, then the node keys from "Id" on
    param_keys: tuple[str, ...]  # keys saved before "Id": the node's parameters (JSON keys)
    ports: tuple[tuple[str, str], ...]  # (Name, Type) in saved order
    instances: int  # how many saved nodes this was harvested from
    params: Mapping[str, Mapping[str, Any]] = field(default_factory=dict, compare=False)  # key -> facts
    lookup: Mapping[str, str] = field(default_factory=dict, compare=False)  # norm(key | GUI name) -> key
    # GUI parameters never seen in a saved file: norm(GUI name) -> (GUI name, "remove spaces" key).
    # Unverified; tools accept them with a warning.
    candidates: Mapping[str, tuple[str, str]] = field(default_factory=dict, compare=False)
    port_names: frozenset[str] = field(default_factory=frozenset, compare=False)  # all saved variants
    # Gaea 3: a port's ``DisplayName`` where it is not its ``Name`` (Colorize "Height" shows "Terrain")
    port_display: Mapping[str, str] = field(default_factory=dict, compare=False)

    ambiguous: Mapping[str, tuple[str, ...]] = field(default_factory=dict, compare=False)

    def port(self, name: str) -> tuple[str, str] | None:
        return next((p for p in self.ports if p[0].lower() == name.lower()), None)

    def order(self, key: str) -> int:
        try:
            return self.key_order.index(key)
        except ValueError:
            return len(self.key_order)

    def key(self, name: str) -> str | None:
        """The JSON key for a JSON key or GUI name (``"Erosion Scale"`` → ``"ErosionScale"``)."""
        return self.lookup.get(norm(name))


@dataclass(frozen=True)
class ModifierTemplate:
    name: str  # "Clamp"
    json_type: str
    key_order: tuple[str, ...]  # parameters, then Name, Parent, HasUI, Intrinsic, Order
    param_keys: tuple[str, ...]
    has_ui: bool  # Gaea writes "HasUI": true for modifiers that have settings
    instances: int

    def key(self, name: str) -> str | None:
        return next((k for k in self.param_keys if norm(k) == norm(name)), None)

    def order(self, key: str) -> int:
        try:
            return self.key_order.index(key)
        except ValueError:
            return len(self.key_order)


@dataclass(frozen=True)
class Templates:
    nodes: Mapping[str, NodeTemplate]
    modifiers: Mapping[str, ModifierTemplate]
    node_tail: tuple[str, ...]
    port_keys: tuple[str, ...]
    meta: Mapping[str, Any]

    def resolve(self, name: str) -> NodeTemplate | None:
        from .g3compat import ALIASES, UNAVAILABLE

        if found := self.nodes.get(name):
            return found
        key = norm(name)
        if known := next((t for n, t in self.nodes.items() if norm(n) == key), None):
            return known
        if str(self.meta.get("gaea_version", "")).startswith("3"):
            for gui, native in ALIASES.items():
                if key == norm(gui):
                    return self.nodes.get(native)
            for gui, hint in UNAVAILABLE.items():
                if key == norm(gui):
                    raise GaeaError("node_unsupported", f"No verified Gaea 3 template for {gui}", hint)
        return None

    def node(self, name: str) -> NodeTemplate:
        found = self.resolve(name)
        if found is None:
            from .g3compat import replacement

            instead = replacement(name)
            if instead and self.meta.get("gaea_version", "").startswith("3"):
                raise GaeaError("retired_node", f"Gaea 3 has no {name} node", f"use {instead}")
            close = difflib.get_close_matches(name, list(self.nodes), n=5, cutoff=0.5)
            raise GaeaError(
                "no_template",
                f"No Gaea-saved node of type {name!r} to learn from",
                ("close: " + ", ".join(close))
                if close
                else "save a terrain with this node from Gaea into data/captures of the data folder; restart",
            )
        return found

    def modifier(self, name: str) -> ModifierTemplate:
        found = next((t for n, t in self.modifiers.items() if norm(n) == norm(name)), None)
        if found is None:
            raise GaeaError(
                "unknown_modifier", f"No modifier type {name!r}", "known: " + ", ".join(self.modifiers)
            )
        return found

    def tail_rank(self, key: str) -> int:
        """Position of a node key among the keys from ``Id`` on (unknown keys: just before Ports)."""
        try:
            return self.node_tail.index(key)
        except ValueError:
            return self.node_tail.index("Ports")


def templates_from_data(data: Mapping[str, Any], unmapped: Mapping[str, Any] | None = None) -> Templates:
    """Templates from harvested data (node_templates.json, plus the candidates of unmapped.json)."""
    tail = tuple(data["node_tail"])
    guesses = (unmapped or {}).get("gui_without_key", {})
    nodes: dict[str, NodeTemplate] = {}
    for name, item in data["nodes"].items():
        params = item["params"]
        lookup = {norm(key): key for key in params}
        labels: dict[str, list[str]] = {}
        for key, facts in params.items():
            for label in {norm(facts[attr]) for attr in ("gui", "label") if facts.get(attr)}:
                labels.setdefault(label, []).append(key)
        ambiguous = {}
        for label, keys in labels.items():
            if len(keys) == 1:
                lookup.setdefault(label, keys[0])
            elif label not in lookup:
                ambiguous[label] = tuple(keys)
        nodes[name] = NodeTemplate(
            name=name,
            json_type=item["type"],
            version=item["version"],
            key_order=tuple(params) + tail,
            param_keys=tuple(params),
            ports=tuple((port, kind) for port, kind in item["ports"]),
            instances=item["instances"],
            params=params,
            lookup=lookup,
            ambiguous=ambiguous,
            candidates={
                norm(gui): (gui, key)
                for gui, key in guesses.get(name, {}).items()
                if norm(gui) not in lookup and key not in params
            },
            port_names=frozenset(
                [port for port, _ in item["ports"]]
                + [port for variant in item.get("port_variants", ()) for port, _ in variant["ports"]]
            ),
            port_display=dict(item.get("port_display", {})),
        )
    modifier_tail = tuple(data["modifier_tail"])
    modifiers = {
        name: ModifierTemplate(
            name=name,
            json_type=item["type"],
            key_order=tuple(item["params"]) + modifier_tail,
            param_keys=tuple(item["params"]),
            has_ui=bool(item["has_ui"]),
            instances=item["instances"],
        )
        for name, item in data["modifiers"].items()
    }
    return Templates(nodes, modifiers, tail, tuple(data["port_keys"]), data.get("meta", {}))


def templates_path() -> Path:
    """``<data folder>/data/node_templates.json``, built by the first-run setup from the user's Gaea."""
    return get_config().templates_file


@lru_cache(maxsize=2)
def _load(path: Path, mtime: float) -> Templates:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GaeaError("templates_missing", f"Cannot read {path.name}: {exc}") from exc
    if data.get("meta", {}).get("format") != SUPPORTED_FORMAT:
        raise GaeaError("templates_format", f"{path.name} has an unknown format")
    try:
        unmapped = json.loads(path.with_name("unmapped.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        unmapped = None
    return templates_from_data(data, unmapped)


def get_templates() -> Templates:
    """The node templates (cached until the file changes).

    The first-run setup builds them in the background; while it runs this waits a moment, then raises
    ``setting_up`` so the tool can say "try again in a few seconds".
    """
    from .. import setup

    cfg = get_config()
    setup.wait_ready(cfg)
    path = cfg.templates_file
    try:
        mtime = path.stat().st_mtime
    except OSError as exc:
        raise GaeaError("templates_missing", f"{path} not found") from exc
    return _load(path, mtime)
