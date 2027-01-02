"""Physical dimensions in metres. Independent of build resolution, regions and base altitude."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import GaeaError
from .serializer import f32, read_terrain
from .skeleton import asset, nodes

DEFAULT_WIDTH_M, DEFAULT_RELIEF_M = 5000.0, 2500.0  # Terrain.Width / Terrain.Height of a new file
MANIFEST_FILE = "build_manifest.json"


def _positive(value: Any) -> bool:
    return (
        isinstance(value, int | float) and not isinstance(value, bool) and 0 < value <= 3.4028234663852886e38
    )


def dimensions(width_m: Any, relief_m: Any) -> dict[str, float]:
    """Validate all three values before a terrain or prepared input is written."""
    if width_m is None or relief_m is None:
        raise GaeaError("missing_argument", "Terrain scale requires both width_m and relief_m")
    if _positive(width_m) and _positive(relief_m):
        width, relief = f32(float(width_m)), f32(float(relief_m))
        if width and relief and _positive(relief / width):
            ratio = f32(relief / width)
            if ratio:
                return {"Width": width, "Height": relief, "Ratio": ratio}
    raise GaeaError(
        "bad_scale",
        "Width, relief and their ratio must be positive finite single-precision numbers",
        "Use metres, e.g. width_m=4096 and relief_m=705.86",
    )


def read(doc: dict[str, Any]) -> dict[str, Any]:
    terrain = asset(doc)["Terrain"]
    return {"width_m": terrain.get("Width"), "relief_m": terrain.get("Height"), "ratio": terrain.get("Ratio")}


def check(doc: dict[str, Any]) -> str | None:
    scale = read(doc)
    if all(value is None for value in scale.values()):
        return None
    try:
        expected = dimensions(scale["width_m"], scale["relief_m"])["Ratio"]
    except GaeaError as exc:
        return exc.message
    ratio = scale["ratio"]
    # Allow older documents rounded to six decimal places, including small ratios.
    if not _positive(ratio) or not math.isclose(
        ratio, expected, rel_tol=1e-6, abs_tol=min(5e-7, expected * 0.01)
    ):
        return f"Terrain.Ratio {ratio!r} differs from Height / Width ({expected})"
    return None


@dataclass(frozen=True)
class TerrainScale:
    """What a normalised height picture measures: its width, the metres between 0 and 1, the level of 0."""

    width_m: float = DEFAULT_WIDTH_M
    relief_m: float = DEFAULT_RELIEF_M
    base_m: float | None = None  # altitude of height 0, when the build knows it
    source: str = "default"  # manifest | terrain | input | given | default
    region: str | None = None

    @property
    def known(self) -> bool:
        return self.source != "default"

    def text(self) -> str:
        base = f", 0 = {self.base_m:g} m" if self.base_m is not None else ""
        where = f", region {self.region}" if self.region else ""
        note = (
            "" if self.known else " (Gaea's default: the real scale was not found, pass width_m + relief_m)"
        )
        return f"{self.width_m:g} m wide, {self.relief_m:g} m of relief{base}{where}{note}"


DEFAULT = TerrainScale()


def _json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _metres(value: Any) -> float | None:
    return float(value) if _positive(value) else None


def _part(data: dict[str, Any], key: str) -> dict[str, Any]:
    found = data.get(key)
    return found if isinstance(found, dict) else {}


def _report_project(folder: Path) -> Path | None:
    """Terrain path recorded by Gaea 3 Swarm's ``report.txt`` (`Project: <path>`)."""
    report = folder / "report.txt"
    if not report.is_file():
        return None
    try:
        for line in report.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            key, _, val = line.partition(":")
            if key.strip() == "Project" and val.strip():
                return Path(val.strip())
    except OSError:
        return None
    return None


def build_root_of(path: Path) -> Path:
    """The build root folder containing ``path`` (walks up out of ``converted`` or ``NodeSubFolder``)."""
    folder = path if path.is_dir() else path.parent
    markers = (MANIFEST_FILE, ".job.json", ".build.terrain", "report.txt", "swarm.txt")
    for candidate in (folder, folder.parent):
        if any((candidate / m).is_file() for m in markers):
            return candidate
    return folder.parent if folder.name == "converted" else folder


def terrain_of_build(folder: Path) -> dict[str, Any] | None:
    """The terrain a build folder was made from: Swarm's copy, job record, or Swarm's report.txt."""
    root = build_root_of(folder)
    recorded = _json(root / ".job.json").get("terrain")
    names = [root / ".build.terrain", *sorted(root.glob("*.terrain"))]
    if isinstance(recorded, str) and recorded:
        names.append(Path(recorded))
    from_report = _report_project(root)
    if from_report is not None:
        names.append(from_report)
    for path in names:
        if path.is_file():
            try:
                return read_terrain(path)
            except GaeaError:
                continue
    return None


def input_of_build(folder: Path) -> Path | None:
    """The picture the terrain of a build folder imports (its first File / Import node with a file)."""
    doc = terrain_of_build(folder)
    for node in nodes(doc).values() if doc is not None else ():
        name = node.get("FileName") or node.get("Filename")
        if isinstance(name, str) and name and Path(name).is_file():
            return Path(name)
    return None


def for_output(path: Path, width_m: float | None = None, relief_m: float | None = None) -> TerrainScale:
    """The scale of a picture: given by hand, else of its build (manifest, then terrain), else of its
    ``.meta.json`` (a prepared DEM), else Gaea's default. A region covers its share of the width."""
    if width_m is not None or relief_m is not None:
        both = dimensions(width_m, relief_m)
        return TerrainScale(both["Width"], both["Height"], None, "given")
    folder = build_root_of(path)
    data = _json(folder / MANIFEST_FILE)
    stored, elevation = _part(data, "scale"), _part(data, "elevation")
    width, relief, source = _metres(stored.get("width_m")), _metres(stored.get("relief_m")), "manifest"
    region = _part(data, "job").get("region") or _json(folder / ".job.json").get("region")
    doc = terrain_of_build(folder) if region or not (width and relief) else None
    if not (width and relief) and doc is not None:
        found = read(doc)
        width, relief, source = _metres(found["width_m"]), _metres(found["relief_m"]), "terrain"
    if width and relief:
        # The level of 0 only holds while the terrain keeps the relief of its source.
        base, span = _number(elevation.get("base_altitude_m")), _metres(elevation.get("source_relief_m"))
        if span is None or not math.isclose(span, relief, rel_tol=1e-3):
            base = None
        if region and doc is not None:
            rows = asset(doc)["Terrain"].get("Regions", {}).get("$values", [])
            share = next(
                (_metres(r.get("ProportionateWidth")) for r in rows if r.get("Name") == region), None
            )
            width *= share or 1.0
        return TerrainScale(width, relief, base, source, str(region) if region else None)
    meta = _json(path.with_suffix(".meta.json"))
    width, relief = _metres(meta.get("auto_width_m")), _metres(meta.get("relief_m"))
    if width and relief:
        return TerrainScale(width, relief, _number(meta.get("base_altitude_m")), "input")
    return DEFAULT
