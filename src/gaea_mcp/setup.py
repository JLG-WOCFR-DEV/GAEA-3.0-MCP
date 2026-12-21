"""First-run setup: build the node data (``node_templates.json``, ``unmapped.json``) from your own Gaea.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

At server start this module combines checked schema and baseline data with the files of the
user's own install (``<Gaea>/Examples/*.terrain`` and ``Resources/Nodes.json`` for the GUI names),
plus any Gaea-saved ``.terrain`` the user put into ``<data folder>/data/captures``, and writes the node
data into ``<data folder>/data``. It runs in a background thread, again whenever the Gaea version (or
this module's ``SETUP_VERSION``) changes.

What is harvested
- nodes: per ``$type`` the newest node ``Version``, its ports (name, type, order), every parameter key
  (keys saved before ``Id``) in saved order with JSON type, a sample value and the GUI name, and the
  values of the optional node keys (``NodeSize`` …).
- modifiers: per ``$type`` the parameter keys and whether Gaea writes ``HasUI``.
- structures: key order and JSON types of every other object kind (Group, Note, Region, Variable, …).
- unmapped.json: nodes without a template, JSON keys without a GUI name, GUI parameters never seen in a
  saved file (with the key they would have if Gaea only removes the spaces: unconfirmed).

The output has no dates or machine names, so an unchanged input gives an unchanged file.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import GAEA_NOT_FOUND_FIX, Config, gaea_version, get_config
from .core.catalog import Catalog, example_paths, load_catalog, norm, short_type
from .core.errors import GaeaError
from .core.g3compat import ALIASES as G3_ALIASES
from .core.g3compat import DISPLAY_NAMES
from .core.serializer import read_terrain

log = logging.getLogger("gaea_mcp.setup")

FORMAT = 1
SETUP_VERSION = 5  # 2.2: label-matched params, homonyms and Mixer 15 layers
UNMAPPED_NAME = "unmapped.json"

# JSON key -> GUI name where the two differ by more than spaces and case.
ALIASES: dict[str, dict[str, str]] = {
    "File": {"FileName": "File"},  # the GUI field "File" is saved as FileName
}

Source = tuple[str, str, dict[str, Any]]  # ("example" | "capture", file stem, document)


# -- small helpers ---------------------------------------------------------------------------------


def kind(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if value is None:
        return "null"
    if isinstance(value, dict):
        return "list" if set(value) - {"$type"} == {"$values"} else "object"
    return "list"


def plain(value: Any, _seen: tuple[int, ...] = ()) -> Any:
    """A JSON-ready copy (floats as numbers, a back-reference as ``"<ref>"``)."""
    if isinstance(value, dict):
        if id(value) in _seen:
            return "<ref>"
        return {k: plain(v, (*_seen, id(value))) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(v, _seen) for v in value]
    if isinstance(value, float):
        return float(value)
    return value


def file_version(doc: dict[str, Any]) -> tuple[int, ...]:
    """The Gaea version that last saved the file, as a sortable tuple."""
    meta = doc.get("Metadata") or {}
    text = str(meta.get("ModifiedVersion") or meta.get("Version") or "")
    return tuple(int(part) for part in text.split(".") if part.isdigit())


def merge_order(sequences: Iterable[Iterable[str]], rank: Callable[[str], float] | None = None) -> list[str]:
    """One key order that agrees with every observed sequence.

    Pairs that were never seen together are ordered by ``rank`` (lower first), then by first sighting.
    """
    first: dict[str, int] = {}
    before: dict[str, set[str]] = defaultdict(set)
    for seq in sequences:
        seq = list(seq)
        for index, key in enumerate(seq):
            first.setdefault(key, len(first))
            before[key].update(seq[:index])
    order: list[str] = []
    left = set(first)
    while left:
        ready = [k for k in left if not (before[k] & left)]
        if not ready:
            raise ValueError(f"saved key orders disagree: {sorted(left)}")
        ready.sort(key=lambda k: (rank(k) if rank else 0, first[k]))
        order.append(ready[0])
        left.remove(ready[0])
    return order


def unordered_pairs(sequences: Iterable[Iterable[str]]) -> list[list[str]]:
    """Key pairs whose order no file settles (not even through a third key)."""
    after: dict[str, set[str]] = defaultdict(set)
    keys: set[str] = set()
    for seq in sequences:
        seq = list(seq)
        keys.update(seq)
        for index, key in enumerate(seq):
            after[key].update(seq[index + 1 :])
    changed = True
    while changed:  # transitive closure
        changed = False
        for key in keys:
            more = set().union(*(after[k] for k in after[key])) - after[key] if after[key] else set()
            if more:
                after[key] |= more
                changed = True
    return sorted([a, b] for a in keys for b in keys if a < b and b not in after[a] and a not in after[b])


class Shape:
    """Key order, JSON types and counts of one kind of object."""

    def __init__(self) -> None:
        self.count = 0
        self.sequences: Counter[tuple[str, ...]] = Counter()
        self.kinds: dict[str, Counter[str]] = defaultdict(Counter)

    def add(self, obj: dict[str, Any]) -> None:
        self.count += 1
        self.sequences[tuple(obj)] += 1
        for key, value in obj.items():
            self.kinds[key][kind(value)] += 1

    def as_dict(self) -> dict[str, Any]:
        keys = merge_order(self.sequences)
        return {
            "n": self.count,
            "keys": {
                k: {"json": "|".join(sorted(self.kinds[k])), "n": sum(self.kinds[k].values())} for k in keys
            },
        }


class ParamStats:
    """Everything seen for one parameter key of one node or modifier type."""

    def __init__(self) -> None:
        self.kinds: Counter[str] = Counter()
        self.values: Counter[str] = Counter()
        self.samples: dict[str, Any] = {}
        self.subkeys: list[tuple[str, ...]] = []

    def add(self, value: Any) -> None:
        self.kinds[kind(value)] += 1
        value = plain(value)
        text = json.dumps(value, sort_keys=True)
        self.values[text] += 1
        self.samples.setdefault(text, value)
        if isinstance(value, dict):
            self.subkeys.append(tuple(value))

    def as_dict(self) -> dict[str, Any]:
        if self.subkeys:  # an object: the fullest one is the most useful sample
            best = max(self.values, key=lambda t: (len(t), self.values[t]))
        else:
            best = max(self.values, key=lambda t: self.values[t])  # most common; first seen on a tie
        out: dict[str, Any] = {
            "json": "|".join(sorted(self.kinds)),
            "sample": self.samples[best],
            "n": sum(self.kinds.values()),
        }
        if self.subkeys:
            out["keys"] = merge_order(self.subkeys)
        return out


# -- harvesting ------------------------------------------------------------------------------------


def _nodes(doc: dict[str, Any]) -> Iterable[dict[str, Any]]:
    for asset in doc["Assets"]["$values"]:
        yield from asset["Terrain"]["Nodes"].values()


def _split(obj: dict[str, Any], marker: str) -> tuple[list[str], list[str]]:
    """Keys as (parameters, keys from ``marker`` on); ``$type`` left out."""
    keys = [k for k in obj if k != "$type"]
    cut = keys.index(marker)
    return keys[:cut], keys[cut:]


def _pick_ports(found: list[tuple[tuple[int, ...], tuple[tuple[str, str], ...]]]) -> dict[str, Any]:
    """Choose a node type's ports from ``(file version, ports)`` sightings.

    Lists holding the same ports in another order count as one list, written the way the newest Gaea
    version saved it. The most common list wins; on a tie the shortest (nodes grow ports when wired).
    """
    by_set: dict[frozenset[tuple[str, str]], dict[tuple[tuple[str, str], ...], list[tuple[int, ...]]]] = {}
    for version, ports in found:
        by_set.setdefault(frozenset(ports), {}).setdefault(ports, []).append(version)
    merged: list[tuple[int, tuple[tuple[str, str], ...]]] = []
    for orders in by_set.values():
        newest = max(orders, key=lambda p: (max(orders[p]), len(orders[p])))
        merged.append((sum(len(v) for v in orders.values()), newest))
    merged.sort(key=lambda item: (-item[0], len(item[1]), item[1]))
    out: dict[str, Any] = {"ports": [list(p) for p in merged[0][1]]}
    if len(merged) > 1:
        out["port_variants"] = [{"n": n, "ports": [list(p) for p in ports]} for n, ports in merged[1:]]
    return out


def _bucket(found: dict[str, dict[str, list[str]]], result: str, node: str, key: str) -> None:
    keys = found.setdefault(result, {}).setdefault(node, [])
    if key not in keys:  # a node can show one GUI name in two sections
        keys.append(key)


def harvest_nodes(
    sources: list[Source], catalog: Catalog, proven: dict[str, Any] | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Node templates plus the unmapped report; ``proven`` = keys proven by builds, when there are any."""
    grouped: dict[str, list[tuple[str, tuple[int, ...], dict[str, Any]]]] = defaultdict(list)
    for origin, _, doc in sources:
        for node in _nodes(doc):
            grouped[node["$type"]].append((origin, file_version(doc), node))

    templates: dict[str, Any] = {}
    keys_without_gui: dict[str, list[str]] = {}
    gui_without_key: dict[str, dict[str, str]] = {}
    mapped = total_gui = by_swarm = 0
    candidates: dict[str, dict[str, list[str]]] = {}  # result -> node -> keys
    saved_keys: dict[str, dict[str, list[str]]] = {}
    for json_type in sorted(grouped, key=short_type):
        name = short_type(json_type)
        found = grouped[json_type]
        newest = max((n.get("Version") or 0) for _, _, n in found)
        group = [item for item in found if (item[2].get("Version") or 0) == newest]
        info = catalog.nodes.get(name)
        gui = {norm(p.name): p for p in info.params} if info else {}
        gui_rank = {norm(p.name): i for i, p in enumerate(info.params)} if info else {}
        alias = {norm(k): norm(v) for k, v in ALIASES.get(name, {}).items()}

        def gui_key(key: str, alias: dict[str, str] = alias) -> str:
            return alias.get(norm(key), norm(key))

        stats: dict[str, ParamStats] = defaultdict(ParamStats)
        sequences: list[list[str]] = []
        extra: dict[str, Counter[str]] = defaultdict(Counter)
        for _, _, node in group:
            params, tail = _split(node, "Id")
            sequences.append(params)
            for key in params:
                stats[key].add(node[key])
            for key in tail:
                if key not in ("Id", "Version", "Name", "Position", "SaveDefinition", "Ports", "Modifiers"):
                    extra[key][json.dumps(plain(node[key]))] += 1
        order = merge_order(
            sequences, lambda k, r=gui_rank, g=gui_key: r.get(g(k), len(r))
        )  # GUI order settles pairs never saved together
        params_out: dict[str, Any] = {}
        for key in order:
            entry = stats[key].as_dict()
            param = gui.get(gui_key(key))
            if param is not None:
                entry["gui"], entry["type"] = param.name, param.type
            params_out[key] = entry
        tested = (proven or {}).get("nodes", {}).get(name, {}).get("params", {})
        for key in params_out:
            if key in tested and tested[key]["result"] not in ("effect", "skipped"):
                _bucket(saved_keys, tested[key]["result"], name, key)
        previous: str | None = None
        for param in info.params if info else ():  # a proven key goes where the GUI order puts it
            have = next((k for k in params_out if gui_key(k) == norm(param.name)), None)
            guess = param.name.replace(" ", "")
            fact = tested.get(guess)
            if have is None and fact and guess not in params_out:
                if fact["result"] != "effect":
                    _bucket(candidates, fact["result"], name, guess)
                    continue
                entry = {"json": kind(fact["value"]), "sample": fact["value"], "n": 0}
                if isinstance(fact["value"], dict):
                    entry["keys"] = list(fact["value"])
                entry.update(gui=param.name, type=param.type, proof="swarm")
                items = list(params_out.items())
                items.insert(list(params_out).index(previous) + 1 if previous else 0, (guess, entry))
                params_out = dict(items)
                have = guess
                by_swarm += 1
            previous = have or previous

        template: dict[str, Any] = {
            "type": json_type,
            "version": group[0][2].get("Version"),
            "instances": len(group),
            "sources": dict(sorted(Counter(origin for origin, _, _ in group).items())),
        }
        template.update(
            _pick_ports(
                [(v, tuple((p["Name"], p["Type"]) for p in n["Ports"]["$values"])) for _, v, n in group]
            )
        )
        display = {
            p["Name"]: p["DisplayName"]
            for _, _, n in group
            for p in n["Ports"]["$values"]
            if p.get("DisplayName") and p["DisplayName"] != p["Name"]
        }
        if display:
            template["port_display"] = dict(sorted(display.items()))
        template["params"] = params_out
        if extra:
            template["extra"] = {k: sorted(json.loads(t) for t in v) for k, v in sorted(extra.items())}
        older = Counter((n.get("Version") or 0) for _, _, n in found if (n.get("Version") or 0) != newest)
        if older:
            template["older"] = [
                {
                    "version": version or None,
                    "instances": count,
                    "param_keys": merge_order(
                        _split(n, "Id")[0] for _, _, n in found if (n.get("Version") or 0) == version
                    ),
                    **_pick_ports(
                        [
                            (v, tuple((p["Name"], p["Type"]) for p in n["Ports"]["$values"]))
                            for _, v, n in found
                            if (n.get("Version") or 0) == version
                        ]
                    ),
                }
                for version, count in sorted(older.items())
            ]
        templates[name] = template

        seen = {gui_key(k) for k in params_out}
        no_gui = [k for k in params_out if gui_key(k) not in gui]
        if no_gui:
            keys_without_gui[name] = no_gui
        if info:
            unseen = {p.name: p.name.replace(" ", "") for p in info.params if norm(p.name) not in seen}
            if unseen:
                gui_without_key[name] = unseen
            total_gui += len(info.params)
            mapped += len(info.params) - len(unseen)

    missing = sorted(n for n in catalog.nodes if n not in templates)
    all_gui = sum(len(n.params) for n in catalog.nodes.values())
    unmapped = {
        "coverage": {
            "node_types_with_template": len(templates),
            "node_types_in_nodes_json": len(catalog.nodes),
            "gui_params_with_key": mapped,
            "gui_params_of_templated_nodes": total_gui,
            "gui_params_of_all_nodes": all_gui,
            "json_keys_without_gui_name": sum(len(v) for v in keys_without_gui.values()),
        },
        "nodes_without_template": missing,
        "nodes_not_in_nodes_json": sorted(n for n in templates if n not in catalog.nodes),
        "keys_without_gui": keys_without_gui,
        "gui_without_key": gui_without_key,
    }
    if proven is not None:
        unmapped["coverage"]["gui_params_with_key_proven_by_swarm_only"] = by_swarm
        unmapped["swarm_test"] = {
            "about": "a build with the key absent against a changed value; effect = Swarm reads the key."
            " Listed here: every key that did not show an effect.",
            **proven.get("meta", {}),
        }
        for label, found in (("candidates", candidates), ("saved_keys", saved_keys)):
            for result in sorted(found):
                unmapped[f"swarm_{label}_{result}"] = found[result]
    return templates, unmapped


def harvest_modifiers(sources: list[Source]) -> tuple[dict[str, Any], list[str]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for _, _, doc in sources:
        for node in _nodes(doc):
            for modifier in node["Modifiers"]["$values"]:
                grouped[modifier["$type"]].append(modifier)
    tail = merge_order(_split(m, "Name")[1] for found in grouped.values() for m in found)
    out: dict[str, Any] = {}
    for json_type in sorted(grouped, key=short_type):
        found = grouped[json_type]
        stats: dict[str, ParamStats] = defaultdict(ParamStats)
        for modifier in found:
            for key in _split(modifier, "Name")[0]:
                stats[key].add(modifier[key])
        order = merge_order(_split(m, "Name")[0] for m in found)
        out[short_type(json_type)] = {
            "type": json_type,
            "instances": len(found),
            "has_ui": any(m.get("HasUI") for m in found),
            "params": {key: stats[key].as_dict() for key in order},
        }
    return out, tail


def harvest_structures(sources: list[Source]) -> dict[str, Any]:
    """Key order and JSON types of everything that is not a node parameter."""
    shapes: dict[str, Shape] = defaultdict(Shape)

    def values(obj: Any) -> list[Any]:
        return obj.get("$values", []) if isinstance(obj, dict) else []

    for _, _, doc in sources:
        shapes["File"].add(doc)
        shapes["Metadata"].add(doc["Metadata"])
        for asset in doc["Assets"]["$values"]:
            shapes["Asset"].add(asset)
            terrain = asset["Terrain"]
            shapes["Terrain"].add(terrain)
            for node in terrain["Nodes"].values():
                shapes["Node (keys from Id on)"].add({k: node[k] for k in _split(node, "Id")[1]})
                if "SaveDefinition" in node:
                    shapes["SaveDefinition"].add(node["SaveDefinition"])
                for port in node["Ports"]["$values"]:
                    shapes["Port"].add(port)
                    if "Record" in port:
                        shapes["Record"].add(port["Record"])
                for modifier in node["Modifiers"]["$values"]:
                    shapes["Modifier (keys from Name on)"].add(
                        {k: modifier[k] for k in _split(modifier, "Name")[1]}
                    )
            for group in terrain.get("Groups", {}).values():
                shapes["Group"].add(group)
            for note in terrain.get("Notes", {}).values():
                shapes["Note"].add(note)
            for tab in values(terrain.get("GraphTabs")):
                shapes["GraphTab"].add(tab)
            for region in values(terrain.get("Regions")):
                shapes["Region"].add(region)
            automation = asset.get("Automation", {})
            shapes["Automation"].add(automation)
            for binding in values(automation.get("Bindings")):
                shapes["Binding"].add(binding)
            for variable in automation.get("Variables", {}).values():
                shapes[f"Variable {variable.get('Type', '(no Type: text)')}"].add(variable)
            shapes["BuildDefinition"].add(asset["BuildDefinition"])
            for profile in asset.get("BuildProfiles", {}).values():
                shapes["BuildProfile"].add(profile)
            shapes["State"].add(asset["State"])
            if isinstance(asset["State"].get("Viewport"), dict):
                shapes["Viewport"].add(asset["State"]["Viewport"])
    return {name: shapes[name].as_dict() for name in sorted(shapes)}


def build(
    sources: list[Source], catalog: Catalog, version: str = "", proven: dict[str, Any] | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(node_templates, unmapped)`` as JSON-ready data."""
    nodes, unmapped = harvest_nodes(sources, catalog, proven)
    modifiers, modifier_tail = harvest_modifiers(sources)
    tails = [_split(node, "Id")[1] for _, _, doc in sources for node in _nodes(doc)]
    ports = [list(p) for _, _, doc in sources for node in _nodes(doc) for p in node["Ports"]["$values"]]
    captures = sorted(name for origin, name, _ in sources if origin == "capture")
    data = {
        "meta": {
            "format": FORMAT,
            "generated_by": f"gaea-mcp setup {SETUP_VERSION}",
            "setup": SETUP_VERSION,
            "gaea_version": version,
            "examples": sum(1 for origin, _, _ in sources if origin == "example"),
            "captures": captures,
            "nodes_seen": sum(1 for _, _, doc in sources for _ in _nodes(doc)),
        },
        "node_tail": merge_order(tails),
        "node_tail_unordered": unordered_pairs(tails),
        "port_keys": merge_order(ports),
        "port_types": sorted(
            {p["Type"] for _, _, doc in sources for n in _nodes(doc) for p in n["Ports"]["$values"]}
        ),
        "modifier_tail": modifier_tail,
        "nodes": nodes,
        "modifiers": modifiers,
        "structures": harvest_structures(sources),
    }
    return data, unmapped


# -- output ----------------------------------------------------------------------------------------


def render(value: Any, levels: int = 4) -> str:
    """Deterministic JSON text: objects are spread over lines down to ``levels``, compact below."""

    def compact(obj: Any) -> str:
        return json.dumps(obj, ensure_ascii=False, separators=(", ", ": "))

    def emit(obj: Any, depth: int) -> str:
        pad = " " * (depth + 1)
        if isinstance(obj, dict) and obj and depth < levels:
            rows = [f"{pad}{json.dumps(k, ensure_ascii=False)}: {emit(v, depth + 1)}" for k, v in obj.items()]
            return "{\n" + ",\n".join(rows) + "\n" + " " * depth + "}"
        if isinstance(obj, list) and obj and depth < levels and all(isinstance(v, dict) for v in obj):
            return "[\n" + ",\n".join(pad + compact(v) for v in obj) + "\n" + " " * depth + "]"
        return compact(obj)

    return emit(value, 0) + "\n"


def read_sources(cfg: Config) -> list[Source]:
    """Every Gaea-saved file to learn from: the install's examples, then the user's own captures.

    A file that cannot be read is skipped (logged): one odd example must not stop the setup.
    """
    out: list[Source] = []
    for origin, folder in (("example", cfg.examples_dir), ("capture", cfg.captures_dir)):
        for path in example_paths(folder):
            try:
                out.append((origin, path.stem, read_terrain(path)))
            except Exception as exc:  # noqa: BLE001 - skip the file, keep the rest
                log.warning("setup: %s skipped: %s", path.name, exc)
    return out


def fingerprint(cfg: Config) -> str:
    """What the node data depends on: the Gaea version, ``Nodes.json`` and the user's captures."""
    parts = [
        f"setup{SETUP_VERSION}",
        gaea_version(cfg),
        f"g3check:{len(g3_accepted())}+{len(g3_accepted('schema_nodes'))}",
    ]
    try:
        captures = sorted(cfg.captures_dir.glob("*.terrain"))
    except OSError:
        captures = []
    for path in (cfg.nodes_json, *captures):
        try:
            stat = path.stat()
            parts.append(f"{path.name}:{stat.st_size}:{int(stat.st_mtime)}")
        except OSError:
            parts.append(f"{path.name}:missing")
    return "|".join(parts)


BASELINE_FILE = Path(__file__).resolve().parent / "data" / "node_baseline.json"


def load_baseline() -> dict[str, Any] | None:
    """The node facts shipped with gaea-mcp (learned on the tested Gaea version); None when unreadable."""
    try:
        return json.loads(BASELINE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("setup: baseline not used: %s", exc)
        return None


G3_CHECK_FILE = BASELINE_FILE.with_name("g3_baseline_check.json")


def g3_accepted(section: str = "nodes") -> set[str]:
    """Node types a Gaea 3 build accepted (scripts/check_g3_baseline.py): ``nodes``, Gaea 2 baseline
    facts; ``schema_nodes``, templates made from the Gaea 3 node classes alone."""
    try:
        found = json.loads(G3_CHECK_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {name for name, result in found.get(section, {}).items() if result == "ok"}


G3_SCHEMA_FILE = BASELINE_FILE.with_name("g3_node_schema.json")
SCHEMA_KINDS = {  # .NET type of a node property -> JSON kind Gaea saves it as
    "Single": "float",
    "Double": "float",
    "Int32": "int",
    "Byte": "int",
    "Boolean": "bool",
    "String": "str",
    "Guid": "str",
    "List`1": "list",
}


def load_g3_schema() -> dict[str, Any] | None:
    """The Gaea 3 node classes (keys, .NET types) read from Gaea.Nodes.dll; None when unreadable."""
    try:
        return json.loads(G3_SCHEMA_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("setup: Gaea 3 schema not used: %s", exc)
        return None


SCHEMA_TYPES = {"Float2": "float2", "Color": "color", "Guid": "guid", "Byte": "byte"}  # else the JSON kind


def _schema_param(prop: dict[str, Any], gui: str, kind_: str | None) -> dict[str, Any]:
    saved = "str" if "enum" in prop else SCHEMA_KINDS.get(prop["type"], "object")
    if kind_ is None:
        kind_ = "enum" if "enum" in prop else SCHEMA_TYPES.get(prop["type"], saved)
    entry: dict[str, Any] = {"json": saved}
    if "default" in prop:
        entry["sample"] = prop["default"]
    entry.update(n=0, gui=gui, type=kind_, proof="schema")
    if "enum" in prop:
        entry["enum"] = list(prop["enum"])
    return entry


def gui_names(keys: Iterable[str], info: Any) -> dict[str, Any]:
    """JSON key -> its GUI parameter (``Nodes.json``/``Help.json``): same name without spaces, else the
    only GUI name that ends or starts with the key ("Sand Amount" -> ``Amount``)."""
    params = list(info.params) if info else []
    found = {k: p for k in keys for p in params if norm(p.name) == norm(k)}
    taken = {norm(p.name) for p in found.values()}
    for key in keys:
        if key in found:
            continue
        near = [
            p
            for p in params
            if norm(p.name) not in taken
            and (norm(p.name).endswith(norm(key)) or norm(p.name).startswith(norm(key)))
        ]
        if len(near) == 1:
            found[key] = near[0]
            taken.add(norm(near[0].name))
    return found


def _class_ports(cls: dict[str, Any]) -> tuple[list[list[str]], dict[str, str]]:
    ports = [[port, kind_] for port, kind_, _ in cls["ports"]]
    return ports, {port: shown for port, _, shown in cls["ports"] if shown and shown != port}


def schema_template(name: str, cls: dict[str, Any], catalog: Catalog, tag: str) -> dict[str, Any] | None:
    """A node template made from a Gaea 3 node class alone (no saved file shows the type)."""
    info = catalog.nodes.get(DISPLAY_NAMES.get(name, name))
    if info is None or "ports" not in cls:
        return None
    gui = gui_names(cls["params"], info)
    params = {  # every saved key; one with no GUI name keeps its key as name
        key: _schema_param(prop, gui[key].name if key in gui else key, gui[key].type if key in gui else None)
        for key, prop in cls["params"].items()
    }
    ports, display = _class_ports(cls)
    return {
        "type": cls["json_type"],
        "version": cls.get("version"),
        "instances": 0,
        "ports": ports,
        "port_display": display,
        "params": params,
        "from": tag,
    }


def apply_g3_schema(
    data: dict[str, Any],
    unmapped: dict[str, Any],
    schema: dict[str, Any],
    catalog: Catalog,
    make: set[str] | None = None,
    tag: str = "schema",
) -> None:
    """Check the node data against the node classes of Gaea 3 (in place).

    A GUI parameter no example saves is only a guess ("remove the spaces"); when the node's class has a
    property of that name, the key is a fact and becomes a template parameter (``proof: "schema"``).
    A node taken from the Gaea 2 baseline keeps only the keys its Gaea 3 class still has (Mountain lost
    ReduceDetails) and gets the ports of the class (Terraces lost Modulation). ``make``: node types
    without a template to make from their class alone (those a Gaea 3 build accepted).
    """
    guesses = unmapped.setdefault("gui_without_key", {})
    confirmed = removed = made = 0
    for name in sorted(make or ()):
        cls = schema["nodes"].get(name)
        if name not in data["nodes"] and cls is not None:
            entry = schema_template(name, cls, catalog, tag)
            if entry is not None:
                data["nodes"][name] = entry
                made += 1
    data["nodes"] = dict(sorted(data["nodes"].items()))
    for name, node in data["nodes"].items():
        cls = schema["nodes"].get(name)
        if cls is None or node.get("from") == tag:
            continue
        props = cls["params"]
        params = dict(node["params"])
        if node.get("from"):  # not seen in a Gaea 3 file: the Gaea 2 baseline
            for key in [k for k in params if k not in props]:
                params.pop(key)
                removed += 1
            if "ports" in cls:
                node["ports"], node["port_display"] = _class_ports(cls)
                node.pop("port_variants", None)
        info = catalog.nodes.get(DISPLAY_NAMES.get(name) or name)
        have = {norm(k) for k in params} | {norm(f.get("gui", "")) for f in params.values()}
        added: dict[str, dict[str, Any]] = {}
        for key, param in gui_names(props, info).items():
            if norm(param.name) in have or key in params:
                continue
            added[key] = _schema_param(props[key], param.name, param.type)
        if added:
            order = list(params)  # the saved order wins; a new key goes after its class predecessor
            previous = None
            for key in props:
                if key in added:
                    order.insert(order.index(previous) + 1 if previous in order else 0, key)
                if key in order:
                    previous = key
            params = {k: params.get(k) or added[k] for k in order}
            confirmed += len(added)
            left = {
                g: k
                for g, k in guesses.get(name, {}).items()
                if norm(g) not in {norm(a["gui"]) for a in added.values()}
            }
            if left:
                guesses[name] = left
            else:
                guesses.pop(name, None)
        node["params"] = params
    for name, node in data["nodes"].items():
        props = schema["nodes"].get(name, {}).get("params", {})
        info = catalog.nodes.get(DISPLAY_NAMES.get(name) or name)
        matched_gui = gui_names(props, info)
        labels = {norm(p.name): p.name for p in info.params} if info else {}
        for key, prop in props.items():
            label = prop.get("label", key)
            if name == "Render" and key == "GITraceQuality":
                label = "GI Ray Quality"
            if norm(label) not in labels:
                continue
            gui = labels[norm(label)]
            facts = node["params"].setdefault(key, _schema_param(prop, gui, None))
            facts["gui"] = gui
            if "label" in prop:
                facts["label"] = prop["label"]
        for key, facts in node["params"].items():
            prop = props.get(key, {})
            if not facts.get("gui") and key in matched_gui:
                facts["gui"] = matched_gui[key].name
            if "range" in prop:
                # The serialized property wins over the GUI label, e.g. Trees.RainShadow is Single.
                facts["range"] = prop["range"]
                facts["type"] = facts["json"] = SCHEMA_KINDS[prop["type"]]
            if prop.get("enum"):
                facts["enum"] = prop["enum"]
                facts["type"] = "enum"
    data["meta"]["schema"] = {
        "gaea_version": schema.get("gaea_version", ""),
        "keys_confirmed": confirmed,
        "baseline_keys_removed": removed,
        "node_types_made": made,
    }
    _g3_coverage(data["nodes"], catalog, unmapped)


def _g3_coverage(nodes: dict, catalog: Catalog, unmapped: dict) -> None:
    """Count catalog entries once, even when saved names differ or a class is undocumented."""
    matched = {gui: gui if gui in nodes else G3_ALIASES.get(gui) for gui in catalog.nodes}
    matched = {gui: name for gui, name in matched.items() if name in nodes}
    unmapped["nodes_without_template"] = sorted(catalog.nodes.keys() - matched.keys())
    unmapped["nodes_not_in_nodes_json"] = sorted(nodes.keys() - set(matched.values()))
    unmapped["aliases"] = {gui: name for gui, name in matched.items() if name != gui}
    without_gui = {}
    mapped = total = ranges = 0
    for gui, name in matched.items():
        facts = nodes[name]["params"]
        keys = {norm(k) for k in facts} | {norm(p.get("gui") or "") for p in facts.values()}
        labels = {norm(p.name) for p in catalog.nodes[gui].params}
        extra = [k for k, p in facts.items() if {norm(k), norm(p.get("gui") or "")}.isdisjoint(labels)]
        if extra:
            without_gui[name] = extra
        total += len(catalog.nodes[gui].params)
        mapped += sum(norm(p.name) in keys for p in catalog.nodes[gui].params)
        ranges += sum("range" in p for p in facts.values())
    unmapped["keys_without_gui"] = without_gui
    unmapped["coverage"].update(
        json_keys_without_gui_name=sum(map(len, without_gui.values())),
        node_types_with_template=len(matched),
        gui_params_with_key=mapped,
        gui_params_of_templated_nodes=total,
        numeric_ranges=ranges,
    )


def _major(version: str) -> int:
    head = str(version).split(".")[0]
    return int(head) if head.isdigit() else 0


def _union(first: dict[str, Any], second: dict[str, Any]) -> dict[str, Any]:
    return {**first, **{k: v for k, v in second.items() if k not in first}}


def merge_baseline(
    data: dict[str, Any],
    unmapped: dict[str, Any],
    baseline: dict[str, Any],
    catalog: Catalog,
    only: set[str] | None = None,
    tag: str = "baseline",
) -> None:
    """Fill what the user's install did not show from the shipped facts (in place).

    The user's own Gaea wins wherever the two can disagree: a node type whose ``Version`` differs from
    the baseline's keeps only what the install's files show. A type of the same version gets the
    baseline's parameter keys too; a type the install's examples never use is taken from the baseline
    when ``Nodes.json`` of the install still lists it.

    ``only``: take nothing but these node types, and only where the install has no template (Gaea 3:
    the Gaea 2 facts of the node types a Gaea 3 Swarm build has accepted); modifiers and key orders are
    then left as the install shows them.
    """
    nodes, filled = data["nodes"], 0
    for name, entry in baseline["nodes"].items():
        mine = nodes.get(name)
        if only is not None:
            if mine is None and name in only and name in catalog.nodes:
                nodes[name] = {**entry, "from": tag}
                filled += 1
            continue
        if mine is None:
            if name in catalog.nodes or not catalog.nodes:
                nodes[name] = {**entry, "from": "baseline"}
                filled += 1
        elif mine.get("version") == entry.get("version"):
            # The baseline's counts stay together (``n`` of a key against ``instances`` says whether Gaea
            # writes the key for every node of the type); keys only the install shows are added.
            nodes[name] = {**entry, "params": _union(entry["params"], mine["params"])}
    data["nodes"] = dict(sorted(nodes.items()))
    if only is not None:
        data["meta"]["baseline"] = {
            "gaea_version": baseline["meta"]["gaea_version"],
            "node_types_filled": filled,
            "filter": tag,
        }
        unmapped["nodes_without_template"] = sorted(n for n in catalog.nodes if n not in data["nodes"])
        unmapped["coverage"]["node_types_with_template"] = len(data["nodes"])
        return
    for name, entry in baseline["modifiers"].items():
        mine = data["modifiers"].get(name)
        if mine is None:
            data["modifiers"][name] = dict(entry)
        else:
            mine["params"] = _union(entry["params"], mine["params"])
            mine["has_ui"] = bool(mine["has_ui"] or entry["has_ui"])
    data["modifiers"] = dict(sorted(data["modifiers"].items()))
    for key, anchor in (("node_tail", "Ports"), ("modifier_tail", None), ("port_keys", None)):
        order = list(baseline[key])
        for extra in data[key]:
            if extra not in order:
                order.insert(order.index(anchor) if anchor in order else len(order), extra)
        data[key] = order
    data["meta"]["baseline"] = {"gaea_version": baseline["meta"]["gaea_version"], "node_types_filled": filled}

    guesses: dict[str, dict[str, str]] = {}
    for name, node in data["nodes"].items():
        source = (
            unmapped["gui_without_key"]
            if not str(node.get("from", "")).startswith("baseline")
            else baseline["gui_without_key"]
        )
        have = {norm(k) for k in node["params"]} | {norm(p.get("gui", "")) for p in node["params"].values()}
        left = {gui: key for gui, key in source.get(name, {}).items() if norm(gui) not in have}
        if left:
            guesses[name] = left
    unmapped["gui_without_key"] = guesses
    unmapped["nodes_without_template"] = sorted(n for n in catalog.nodes if n not in data["nodes"])
    unmapped["coverage"]["node_types_with_template"] = len(data["nodes"])


def build_current(cfg: Config | None = None) -> tuple[str, str]:
    """The text of ``node_templates.json`` and ``unmapped.json`` for the Gaea install on disk right now."""
    cfg = cfg or get_config()
    sources = read_sources(cfg)
    if not any(origin == "example" for origin, _, _ in sources):
        raise GaeaError(
            "examples_missing",
            f"No readable .terrain in {cfg.examples_dir}",
            "the node data is learned from Gaea's own example files: repair the Gaea install",
        )
    catalog = load_catalog(cfg)
    data, unmapped = build(sources, catalog, gaea_version(cfg))
    baseline = load_baseline()
    if baseline is not None and _major(baseline["meta"].get("gaea_version", "")) == cfg.major:
        merge_baseline(data, unmapped, baseline, catalog)  # the shipped facts are Gaea 2 facts
    elif baseline is not None and cfg.major >= 3:
        accepted = g3_accepted()
        if accepted:
            merge_baseline(data, unmapped, baseline, catalog, only=accepted, tag="baseline-g2")
    if cfg.major >= 3 and (schema := load_g3_schema()) is not None:
        apply_g3_schema(data, unmapped, schema, catalog, make=g3_accepted("schema_nodes"))
    data["meta"]["fingerprint"] = fingerprint(cfg)
    return render(data), render(unmapped, levels=2)


def coverage_line(data: dict[str, Any], unmapped: dict[str, Any]) -> str:
    cov, meta = unmapped["coverage"], data["meta"]
    return (
        f"{cov['node_types_with_template']} of {cov['node_types_in_nodes_json']} node types, "
        f"{len(data['modifiers'])} modifiers, from {meta['examples']} examples"
        f" + {len(meta['captures'])} captures (Gaea {meta['gaea_version']})"
    )


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        temp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(temp, path)  # atomic: another gaea-mcp process may be reading or writing too
    finally:
        temp.unlink(missing_ok=True)


def stored_meta(cfg: Config) -> dict[str, Any]:
    """``meta`` of the node data on disk; ``{}`` when there is none or it cannot be read."""
    try:
        with cfg.templates_file.open("r", encoding="utf-8") as fh:
            head = fh.read(65536)  # "meta" is the first key of the file
        meta, _ = json.JSONDecoder().raw_decode(head, head.index("{", 1))
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def is_current(cfg: Config) -> bool:
    meta = stored_meta(cfg)
    return meta.get("format") == FORMAT and meta.get("fingerprint") == fingerprint(cfg)


def run(cfg: Config | None = None, force: bool = False) -> str:
    """Build the node data when it is missing or stale; returns one line saying what happened."""
    cfg = cfg or get_config()
    if not cfg.gaea_found:
        raise GaeaError("gaea_not_found", f"{cfg.swarm_exe} not found", GAEA_NOT_FOUND_FIX)
    if not force and is_current(cfg):
        return "node data is up to date"
    started = time.monotonic()
    templates_text, unmapped_text = build_current(cfg)
    _write(cfg.templates_file.with_name(UNMAPPED_NAME), unmapped_text)
    _write(cfg.templates_file, templates_text)
    line = coverage_line(json.loads(templates_text), json.loads(unmapped_text))
    log.info("setup: node data built in %.1f s: %s", time.monotonic() - started, line)
    return f"node data built: {line}"


# -- background setup at server start --------------------------------------------------------------


@dataclass
class Status:
    state: str = "idle"  # idle | running | ready | failed
    note: str = "not started"
    code: str = ""
    fix: str = ""


_status = Status()
_lock = threading.Lock()
_done = threading.Event()


def status() -> Status:
    return _status


def reset() -> None:
    """Forget what happened (tests, and after the configuration changed)."""
    global _status
    with _lock:
        _status = Status()
        _done.clear()


def _work(cfg: Config) -> None:
    global _status
    try:
        note = run(cfg)
        _status = Status("ready", note)
    except GaeaError as exc:
        _status = Status("failed", exc.message, exc.code, exc.fix)
        log.warning("setup failed: %s (%s)", exc.message, exc.fix)
    except Exception as exc:  # noqa: BLE001 - the server keeps running; doctor shows the reason
        _status = Status("failed", f"{type(exc).__name__}: {exc}", "setup_failed")
        log.exception("setup failed")
    finally:
        _done.set()


def start(cfg: Config | None = None) -> None:
    """Start the setup in the background, once; a failed one is tried again on the next call."""
    global _status
    cfg = cfg or get_config()
    with _lock:
        if _status.state in ("running", "ready"):
            return
        _status = Status("running", "building the node data from your Gaea install")
        _done.clear()
        threading.Thread(target=_work, args=(cfg,), name="gaea-setup", daemon=True).start()


def wait_ready(cfg: Config | None = None, timeout: float | None = None) -> None:
    """Return once the node data is there; raise ``setting_up`` (or why it failed) when it is not.

    Never blocks longer than ``timeout`` (default ``SETUP_WAIT_S``): a tool answers "try again" instead.
    """
    cfg = cfg or get_config()
    if _status.state != "ready":
        start(cfg)
        _done.wait(cfg.setup_wait_s if timeout is None else timeout)
    found = _status
    if found.state == "ready":
        return
    if found.state == "failed":
        raise GaeaError(found.code or "setup_failed", f"Setup failed: {found.note}", found.fix)
    raise GaeaError(
        "setting_up",
        "First-run setup is still building the node data from your Gaea install",
        "try again in a few seconds (gaea doctor shows the progress)",
    )


def status_line(cfg: Config | None = None) -> tuple[bool, str]:
    """``(ok, text)`` for ``gaea doctor``."""
    cfg = cfg or get_config()
    found = _status
    if found.state == "ready" or (found.state == "idle" and is_current(cfg)):
        meta = stored_meta(cfg)
        version = meta.get("gaea_version", "?")
        return True, f"Setup: ready (node data for Gaea {version}: {cfg.templates_file})"
    if found.state == "running":
        return False, "Setup: still running (building the node data; try again in a few seconds)"
    if found.state == "failed":
        return False, f"Setup: failed: {found.note} | fix: {found.fix or 'see gaea logs'}"
    return False, "Setup: not started (node data missing or for another Gaea version)"
