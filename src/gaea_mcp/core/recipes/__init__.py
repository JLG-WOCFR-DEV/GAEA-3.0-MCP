"""Presets: ready GraphSpecs with knobs (``create from_preset``, ``catalog list_presets``).

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

A built-in preset is one JSON file in this folder::

    {"name": "volcano", "title": "…", "about": "one line", "words": ["volcano", …],
     "based_on": "Volcano",                      the shipped example it follows
     "knobs": {"seed":   {"type": "int", "default": 4711, "min": 1, "max": 65535, "targets": ["v.Seed"]},
               "height": {"type": "float", "default": 0.8, "min": 0.3, "max": 1.5, "targets": ["v.Height"],
                          "about": "…"},
               "snow":   {"type": "bool", "default": false, "about": "…"}},
     "spec": { GraphSpec; a node may carry "when": "<bool knob>" }}

Rules:
- **Every preset has the knob ``seed``.** It becomes the terrain variable ``seed`` (Int), bound to the
  knob's targets, so ``build variations`` can re-roll it. Every other node seed is drawn from
  ``random.Random(seed)`` in node order: the same preset, knobs and seed give the same file.
- A knob writes its value to its ``targets`` (``"<spec node id>.<Param>"``). A key with a dot that is not
  a knob is a direct parameter override.
- A node with ``"when": "<knob>"`` is left out while that bool knob is false; its consumers are wired
  to the node that fed its ``In`` port.

A preset saved by ``files save_as_preset`` (``WORKSPACE\\presets\\<name>.json``) has a spec only. Without
a seed it rebuilds the saved terrain; with a seed every node seed is drawn anew from that seed. Direct
overrides work as above.
"""

from __future__ import annotations

import copy
import difflib
import json
import random
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from ...config import Config, get_config
from ..catalog import norm
from ..errors import GaeaError

SEED_MIN, SEED_MAX = 1, 65535
KNOB_TYPES = ("int", "float", "bool", "choice")
USER_DIR = "presets"


@dataclass(frozen=True)
class Preset:
    name: str
    about: str
    spec: Mapping[str, Any]
    knobs: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    title: str = ""
    words: tuple[str, ...] = ()
    based_on: str = ""
    builtin: bool = True
    path: Path | None = None

    def line(self) -> str:
        knobs = ", ".join(self.knobs) or "seed"
        return f"{self.name}: {self.about} | knobs: {knobs}"

    def knob_line(self, name: str) -> str:
        knob = self.knobs[name]
        kind = knob.get("type", "float")
        if kind == "bool":
            span = "true|false"
        elif kind == "choice":
            span = "|".join(str(c) for c in knob.get("choices", ()))
        else:
            span = f"{knob.get('min')}..{knob.get('max')}"
        about = f" - {knob['about']}" if knob.get("about") else ""
        return f"{name} ({kind} {span}, default {json.dumps(knob.get('default'))}){about}"


def _read(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("spec"), dict) else None


def builtin_dir() -> Path:
    return Path(__file__).resolve().parent


def load_presets(cfg: Config | None = None) -> dict[str, Preset]:
    """Built-in presets, then the user's saved ones (a saved one never hides a built-in name)."""
    cfg = cfg or get_config()
    found: dict[str, Preset] = {}
    for path in sorted(builtin_dir().glob("*.json")):
        data = _read(path)
        if data is None:
            continue
        found[data["name"]] = Preset(
            name=data["name"],
            about=str(data.get("about", "")),
            spec=data["spec"],
            knobs=data.get("knobs", {}),
            title=str(data.get("title", "")),
            words=tuple(data.get("words", ())),
            based_on=str(data.get("based_on", "")),
            path=path,
        )
    folder = cfg.workspace / USER_DIR
    if folder.is_dir():
        for path in sorted(folder.glob("*.json")):
            data = _read(path)
            if data is None or str(data.get("name", path.stem)) in found:
                continue
            name = str(data.get("name", path.stem))
            count = len(data["spec"].get("nodes", ()))
            found[name] = Preset(
                name=name,
                about=f"saved from {data.get('source', '?')} ({count} nodes)",
                spec=data["spec"],
                knobs=data.get("knobs", {}),
                builtin=False,
                path=path,
            )
    return found


PRESET_WORDS = Path(__file__).resolve().parents[2] / "data" / "preset_words.json"


def _tokens(text: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", text.lower()) if len(t) > 2}


@lru_cache(maxsize=1)
def prompt_words() -> dict[str, frozenset[str]]:
    """Preset -> the words that point at it (package data ``preset_words.json``; empty without the file)."""
    try:
        table = json.loads(PRESET_WORDS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {name: frozenset(_tokens(" ".join(words))) for name, words in table.items()}


def _same_word(a: str, b: str) -> bool:
    return a == b or (len(a) >= 5 and len(b) >= 5 and a[:5] == b[:5])  # volcanic ~ volcano


def rank_presets(text: str, presets: Mapping[str, Preset]) -> list[tuple[str, int, float]]:
    """Every preset as (name, word hits, name similarity), the closest first.

    Hits: words of ``text`` found in the preset's word list (preset_words.json, the preset's own
    ``words`` and its name). Equal hits are ordered by how alike the text and the name are.
    """
    asked = _tokens(text)
    table = prompt_words()
    rows = []
    for name, preset in presets.items():
        known = set(table.get(name, ())) | _tokens(" ".join(preset.words)) | _tokens(name)
        hits = sum(1 for word in asked if any(_same_word(word, other) for other in known))
        rows.append((name, hits, difflib.SequenceMatcher(None, norm(text), norm(name)).ratio()))
    return sorted(rows, key=lambda row: (-row[1], -row[2], row[0]))


def get_preset(name: str, cfg: Config | None = None) -> Preset:
    presets = load_presets(cfg)
    found = presets.get(name) or next((p for n, p in presets.items() if norm(n) == norm(name)), None)
    if found is None:
        closest = ", ".join(row[0] for row in rank_presets(name, presets)[:3])
        raise GaeaError(
            "unknown_preset", f"No preset {name!r}", f"closest: {closest} | all: " + ", ".join(presets)
        )
    return found


def _knob_value(preset: str, name: str, knob: Mapping[str, Any], value: Any) -> Any:
    kind = knob.get("type", "float")

    def bad(want: str) -> GaeaError:
        return GaeaError("bad_value", f"{preset} knob {name} needs {want}, got {value!r}", f"pass {want}")

    if kind == "bool":
        if not isinstance(value, bool):
            raise bad("true or false")
        return value
    if kind == "choice":
        choices = [str(c) for c in knob.get("choices", ())]
        match = next((c for c in choices if norm(c) == norm(str(value))), None)
        if match is None:
            raise bad("one of " + "|".join(choices))
        return match
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise bad("a number")
    low, high = knob.get("min"), knob.get("max")
    if (low is not None and value < low) or (high is not None and value > high):
        raise bad(f"a number from {low} to {high}")
    if kind == "int":
        if float(value) != int(value):
            raise bad("a whole number")
        return int(value)
    return float(value)


def _drop_node(spec: dict[str, Any], node_id: str) -> None:
    """Leave a node out: its consumers are wired to whatever fed its ``In`` port."""
    feed = next(
        (e for e in spec["edges"] if e["to"] == node_id and e.get("to_port", "In") == "In"),
        None,
    )
    edges = []
    for edge in spec["edges"]:
        if edge["to"] == node_id:
            continue
        if edge["from"] == node_id:
            if feed is None or edge.get("from_port", "Out") != "Out":
                continue
            edge = {**edge, "from": feed["from"]}
            edge.pop("from_port", None)
            if feed.get("from_port"):
                edge["from_port"] = feed["from_port"]
        edges.append(edge)
    spec["edges"] = edges
    spec["nodes"] = [n for n in spec["nodes"] if n["id"] != node_id]
    marked = {e["node"] for e in spec.get("exports", [])}
    exports = []
    for export in spec.get("exports", []):  # the export moves to the node that takes its place
        if export["node"] == node_id:
            if feed is None or feed["from"] in marked or export.get("port") or export.get("ports"):
                continue
            export = {**export, "node": feed["from"]}
        exports.append(export)
    spec["exports"] = exports
    for variable in spec.get("variables", []):
        variable["bind"] = [b for b in variable.get("bind", []) if b.split(".", 1)[0] != node_id]


def build_spec(
    preset: Preset,
    seed: int | None = None,
    knobs: Mapping[str, Any] | None = None,
    name: str | None = None,
    rng: random.Random | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The GraphSpec of a preset with its knobs applied; returns (spec, the values used)."""
    given = dict(knobs or {})
    table = preset.knobs
    seed_knob = table.get("seed", {})
    if seed is None:
        seed = given.pop("seed", None)
    else:
        given.pop("seed", None)
    keep_seeds = seed is None and "seed" not in table  # a saved preset without a seed: the saved terrain
    if seed is None and not keep_seeds:
        seed = (rng or random).randint(SEED_MIN, SEED_MAX)
    if keep_seeds:
        pass
    elif isinstance(seed, bool) or not isinstance(seed, int) or not SEED_MIN <= seed <= SEED_MAX:
        raise GaeaError(
            "bad_value", f"seed must be a whole number {SEED_MIN}..{SEED_MAX}, got {seed!r}", "pass seed"
        )
    names = {norm(k): k for k in table}
    values: dict[str, Any] = {k: v.get("default") for k, v in table.items() if k != "seed"}
    overrides: dict[str, Any] = {}
    for key, value in given.items():
        knob = names.get(norm(str(key)))
        if knob is not None:
            values[knob] = _knob_value(preset.name, knob, table[knob], value)
        elif "." in str(key):
            overrides[str(key)] = value
        else:
            raise GaeaError(
                "unknown_knob",
                f"{preset.name} has no knob {key!r}",
                "knobs: " + ", ".join(table or ["seed"]) + '; or "<node>.<Param>" for one parameter',
            )
    spec = copy.deepcopy(dict(preset.spec))
    spec["name"] = name or preset.name
    spec.setdefault("edges", [])
    for node in list(spec["nodes"]):
        when = node.pop("when", None)
        if when is not None and not values.get(when, False):
            _drop_node(spec, node["id"])
    nodes = {n["id"]: n for n in spec["nodes"]}
    if "seed" not in table and not keep_seeds:  # a saved preset re-rolled: every node seed is drawn anew
        for node in spec["nodes"]:
            node.get("params", {}).pop("Seed", None)
        for variable in spec.get("variables", []):  # a saved "seed" variable takes the new seed
            if str(variable.get("name", "")).lower() == "seed" and variable.get("type") == "Int":
                variable["value"] = seed

    def put(target: str, value: Any, strict: bool) -> None:
        node_id, _, param = target.partition(".")
        if node_id not in nodes:
            if strict:
                raise GaeaError(
                    "unknown_spec_node",
                    f"{preset.name} has no node {node_id!r}",
                    "nodes: " + ", ".join(nodes),
                )
            return  # the node is left out by a "when" knob
        nodes[node_id].setdefault("params", {})[param] = value

    for knob, value in values.items():
        if value is None:
            continue
        for target in table[knob].get("targets", ()):
            put(target, value, strict=False)
    for target, value in overrides.items():
        put(target, value, strict=True)
    bind = [t for t in seed_knob.get("targets", ()) if t.split(".", 1)[0] in nodes]
    if bind:
        spec["variables"] = [v for v in spec.get("variables", []) if v.get("name") != "seed"]
        spec["variables"].insert(
            0, {"name": "seed", "type": "Int", "value": seed, "min": SEED_MIN, "max": SEED_MAX, "bind": bind}
        )
    return spec, {"seed": seed, **values, **overrides}
