"""From a picture to a terrain: the image-import pipeline and the checklist for a photo.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

A height map, a sketch or an aerial picture is prepared (core/images) and read by an import node:
File -> Autolevel -> Erosion2 -> SatMap (File node: absolute path, Relative Path off). On Gaea 3 the
spec is rewritten (core/g3compat) to Import -> Adjust (Autolevel) -> Erosion2 -> Colorize (SatMaps).

``faithful`` keeps a survey as it is: the height map is written before any erosion, and the erosion only
serves to find where water runs and debris settles (masks). Erosion moves a real relief by tens of metres,
even at its lowest setting.

A photo holds no heights and there is no depth model, so for a photo the answer is a short
checklist: the model looks at the picture and picks a preset and knobs.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import Config, get_config
from .errors import GaeaError
from .recipes import load_presets

# Erosion2 values per style: how much the erosion may change the shapes of the picture
STYLES: dict[str, dict[str, float]] = {
    "subtle": {"Duration": 6.0, "Downcutting": 0.05},
    "natural": {"Duration": 25.0, "Downcutting": 0.2},
    "dramatic": {"Duration": 55.0, "Downcutting": 0.5},
}


FAITHFUL = "faithful"
CLIFF_DEG = 50.0
GROUND = {
    "Mode": "Gradient",
    "Start": {"R": 0.10, "G": 0.13, "B": 0.07},
    "End": {"R": 0.42, "G": 0.40, "B": 0.28},
}
ROCK = {
    "Mode": "Gradient",
    "Start": {"R": 0.50, "G": 0.49, "B": 0.46},
    "End": {"R": 0.84, "G": 0.83, "B": 0.80},
}


def faithful_spec(image: Path, name: str, resolution: int | None = None, major: int = 3) -> dict[str, Any]:
    """The GraphSpec that writes ``image`` as it is, with cliff, flow and deposit masks and a colour map."""
    mask = {"intent": "Mask", "format": "PNG16"}
    if major >= 3:  # plain ground, then limestone on the cliffs: a SatMap draws agate bands on a real relief
        colour = [
            {"id": "g", "type": "Colorize", "name": "Ground_color", "params": GROUND},
            {"id": "c", "type": "Colorize", "name": "Rock_color", "params": {**ROCK, "Mask": "Custom"}},
        ]
        wires = [
            {"from": "a", "to": "g"},
            {"from": "g", "to": "c"},
            {"from": "a", "to": "c", "to_port": "Height"},
            {"from": "s", "to": "c", "to_port": "Custom"},
        ]
    else:
        colour = [{"id": "c", "type": "SatMap", "params": {"LibraryItem": 176}}]
        wires = [{"from": "a", "to": "c"}]
    return {
        "name": name,
        **({"resolution": resolution} if resolution else {}),
        "nodes": [
            {"id": "f", "type": "File", "params": {"FileName": str(image)}},
            {"id": "a", "type": "Autolevel", "name": "Relief"},
            {
                "id": "s",
                "type": "Slope",
                "name": "Cliffs",
                "params": {"Range": [CLIFF_DEG, 90.0], "Falloff": 6.0},
            },
            {"id": "e", "type": "Erosion2", "name": "Erosion_for_masks", "params": dict(STYLES["subtle"])},
            {"id": "d", "type": "Autolevel", "name": "Deposits"},
            {"id": "w", "type": "Autolevel", "name": "Flow"},
            *colour,
        ],
        "edges": [
            {"from": "f", "to": "a"},
            {"from": "a", "to": "s"},
            {"from": "a", "to": "e"},
            {"from": "e", "from_port": "Deposits", "to": "d"},
            {"from": "e", "from_port": "Flow", "to": "w"},
            *wires,
        ],
        "exports": [
            {"node": "a", "filename": "Height", "format": "PNG16"},
            {"node": "s", "filename": "Mask_Cliffs", **mask},
            {"node": "d", "filename": "Mask_Deposits", **mask},
            {"node": "w", "filename": "Mask_Flow", **mask},
            {"node": "c", "filename": "Color", "format": "PNG8"},
        ],
    }


def heightmap_spec(
    image: Path, name: str, style: str = "natural", resolution: int | None = None, major: int = 3
) -> dict[str, Any]:
    """The GraphSpec that reads ``image`` (a prepared height map) and erodes and colours it.

    Written with Gaea 2's nodes; on Gaea 3 graph.from_spec rewrites them (core/g3compat)."""
    if style == FAITHFUL:
        return faithful_spec(image, name, resolution, major)
    if style not in STYLES:
        raise GaeaError("bad_style", f"style {style!r}", "use " + ", ".join((FAITHFUL, *STYLES)))
    return {
        "name": name,
        **({"resolution": resolution} if resolution else {}),
        "nodes": [
            {"id": "f", "type": "File", "params": {"FileName": str(image)}},
            {"id": "a", "type": "Autolevel"},
            {"id": "e", "type": "Erosion2", "params": dict(STYLES[style])},
            {"id": "c", "type": "SatMap", "params": {"LibraryItem": 176, "Enhance": "Equalize"}},
        ],
        "edges": [{"from": "f", "to": "a"}, {"from": "a", "to": "e"}, {"from": "e", "to": "c"}],
        "exports": [
            {"node": "e", "filename": "Height", "format": "PNG16"},
            {"node": "c", "filename": "Color", "format": "PNG8"},
        ],
    }


def photo_checklist(image: Path, size: tuple[int, int], cfg: Config | None = None) -> list[str]:
    """What to do with a photo: look, pick a preset and knobs, build, compare."""
    presets = ", ".join(p.name for p in load_presets(cfg or get_config()).values() if p.builtin)
    return [
        f"photo: {image.name} ({size[0]}x{size[1]}). No terrain written: a photo holds no heights.",
        f"Look at the picture ({image}) and decide:",
        "1. landform -> preset: " + presets,
        "2. relief: tall, sharp, young -> height up, erosion down; low, soft, old -> erosion up",
        "3. surface: snow -> snow=true; sea or lake -> island / sea_level; dry rock -> desert, mesa, canyon",
        "4. size of the forms: one big form or many small ones -> scale",
        "then: catalog list_presets name=<preset> (knobs) -> create from_preset preset=<preset> knobs={…}",
        "-> build start -> preview image; compare with the photo and change one knob at a time",
    ]
