"""Gaea 2 node types that Gaea 3 retired, rewritten as their Gaea 3 replacements in graph specs.

Gaea 3.0's release guide ("Where familiar nodes went") folds several Gaea 2 nodes into new ones: the
colour nodes into Colorize, File into Import, Autolevel into Adjust, the gradient nodes into Gradient,
DuneSea into the dune and sand tools. A GraphSpec (a preset, or one written by the model) that still
names a Gaea 2 node is rewritten here before it is built, so the same presets work on both versions.

Only parameters the replacement keeps under the same JSON key are carried over; the rest are dropped
and reported. Every rewrite below was built with Gaea 3.0.0.3000's Swarm.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

# Help.json display names differ from the classes saved in .terrain files.
ALIASES = {"Flow": "FlowMap", "Math": "MathX"}
DISPLAY_NAMES = {native: gui for gui, native in ALIASES.items()}
ALIASES["TriplanarDisplace"] = "TriplanarDisplacement"
UNAVAILABLE = {
    "CutNoise": "Swarm 3.0.0.3000 rejects CutNoise. Bake the noise in Gaea and use Import.",
    "FileSequence": "Swarm rejects FileSequence. Use Import with the path to one specific frame.",
    "Pond": "Swarm rejects Pond. Use an imported heightfield or author the pond in Gaea.",
    "SpectralEmbedder": "Swarm rejects this hidden node. Bake its result in Gaea and use Import.",
    "Macro": "A Macro needs an installed definition and its ID. Use files list_macros and a saved graph.",
    "MacroName": "This is a macro placeholder. Use a saved graph with a defined macro.",
}


# Gaea 2 type -> (Gaea 3 type, fixed parameters, Gaea 2 keys carried over, renamed keys)
REWRITES: dict[str, tuple[str, dict[str, Any], tuple[str, ...], dict[str, str]]] = {
    "Autolevel": ("Adjust", {"Autolevel": True}, (), {}),
    "SatMap": ("Colorize", {"Mode": "SatMaps"}, ("Library", "LibraryItem", "Reverse", "Enhance", "Seed"), {}),
    "Tint": ("Colorize", {"Mode": "Gradient"}, ("Start", "End"), {}),
    "CLUTer": ("Colorize", {"Mode": "CLUT"}, (), {}),
    "File": ("Import", {"RelativePath": False}, ("FileName", "IsRGB"), {"FileName": "Filename"}),
    # Sand is Gaea 3's dune field; at its default scale it is a ripple texture, Scale 4 gives dunes
    "DuneSea": ("Sand", {"Scale": 4.0}, ("Height", "Direction", "Seed"), {}),
    "Thermal2": ("Thermal", {}, ("Duration", "Seed"), {}),
}

# Gaea 2 parameters a kept Gaea 3 node no longer has (Gaea.Nodes.dll 3.0.0.3000): dropped, with a note
DROPPED_PARAMS: dict[str, tuple[str, ...]] = {
    "Mountain": ("ReduceDetails",),
}

# Gaea 2 types with no rewrite: where to look instead (shown in the error)
RETIRED_HINTS: dict[str, str] = {
    "SuperColor": "Colorize",
    "Synth": "Colorize",
    "LinearGradient": "Gradient",
    "RadialGradient": "Gradient",
    "Cone": "Gradient",
    "Hemisphere": "Gradient",
    "Clamp": "Adjust (Clamp) or the Clamp modifier",
    "Clip": "Adjust",
}


LEGACY_GUIDE = "LegacyIndexGuide.json"  # Gaea 2 (library, index) -> gradient GUID
GRADIENTS = "Gradients.json"  # the Gaea 3 gradient library, in LibraryItem order


@lru_cache(maxsize=4)
def _color_library(folder: str) -> tuple[dict[str, dict[str, str]], dict[str, int]]:
    root = Path(folder)
    guide = json.loads((root / LEGACY_GUIDE).read_text(encoding="utf-8-sig"))["Libraries"]
    gradients = json.loads((root / GRADIENTS).read_text(encoding="utf-8-sig"))["Gradients"]
    return guide, {item["Id"]: index for index, item in enumerate(gradients)}


def legacy_satmap(color_dir: Path | None, library: str, item: int) -> tuple[str, int] | None:
    """The Gaea 3 gradient (CLUT GUID, LibraryItem) of Gaea 2's SatMap ``library``/``item``.

    Gaea 3's Colorize picks its SatMap by ``CLUT`` GUID (``LibraryItem`` is the GUID's position in
    Resources/Color/Gradients.json); Gaea ships the Gaea 2 index table next to it.
    """
    if color_dir is None:
        return None
    try:
        guide, position = _color_library(str(color_dir))
    except (OSError, ValueError, KeyError):
        return None
    guid = guide.get(library, {}).get(str(item))
    if guid is None or guid not in position:
        return None
    return guid, position[guid]


def replacement(name: str) -> str | None:
    """The Gaea 3 node to use instead of a retired Gaea 2 node, if there is one."""
    if name in REWRITES:
        return REWRITES[name][0]
    return RETIRED_HINTS.get(name)


def rewrite_spec(
    spec: Mapping[str, Any], known: Mapping[str, Any], color_dir: Path | None = None
) -> tuple[dict[str, Any], list[str]]:
    """``spec`` with retired Gaea 2 node types replaced; ``known``: node types the templates have.

    ``color_dir``: Gaea 3's Resources/Color, to turn a SatMap library index into its gradient.

    A node type the templates know is never rewritten (a capture can teach an old type back).
    """
    out = copy.deepcopy(dict(spec))
    notes: list[str] = []
    for node in out.get("nodes", ()):
        kind = node.get("type")
        if kind in known:
            _drop_params(node, known[kind], notes)
            continue
        if kind not in REWRITES:
            continue
        target, fixed, carried, renamed = REWRITES[kind]
        params = node.get("params") or {}
        kept = {renamed.get(k, k): v for k, v in params.items() if k in carried}
        dropped = [k for k in sorted(params) if k not in carried]
        node["type"] = target
        node["params"] = {**fixed, **kept}
        if kind == "SatMap":
            dropped += _satmap(node["params"], color_dir)
        notes.append(
            f"Gaea 3: {kind} ({node.get('id')}) became {target}"
            + (f"; dropped {', '.join(dropped)}" if dropped else "")
        )
    return out, notes


def _drop_params(node: dict[str, Any], template: Any, notes: list[str]) -> None:
    """Remove the Gaea 2 parameters of ``node`` that its Gaea 3 template does not have."""
    params = node.get("params") or {}
    keys = set(getattr(template, "param_keys", ()) or ())
    gone = [k for k in DROPPED_PARAMS.get(node.get("type", ""), ()) if k in params and k not in keys]
    for key in gone:
        params.pop(key)
    if gone:
        notes.append(f"Gaea 3: {node.get('type')} ({node.get('id')}) has no {', '.join(gone)}; dropped")


def _satmap(params: dict[str, Any], color_dir: Path | None) -> list[str]:
    """Gaea 2 SatMap ``Library``/``LibraryItem`` -> Gaea 3 ``CLUT``/``LibraryItem``; returns what was lost."""
    library = params.pop("Library", "Rock")  # Gaea 2's default library
    item = params.pop("LibraryItem", None)
    if item is None:
        return []
    found = legacy_satmap(color_dir, str(library), int(item))
    if found is None:
        return [f"LibraryItem ({library} {item}: no Gaea 3 gradient found)"]
    params["CLUT"], params["LibraryItem"] = found
    return []
