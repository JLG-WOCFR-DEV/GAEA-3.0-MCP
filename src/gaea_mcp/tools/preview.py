"""Tool ``preview``: look at build outputs, and measure them.

Authors: Thilothaman Viswesvaran <thiloth.studio@gmail.com>, Jérôme Le Gousse (2.4: scale, 3D, overlay,
sheet, compare)

``image`` shows one output (a height map as hillshade, a mask as grey, a colour map as it is);
``render3d`` the terrain in perspective; ``overlay`` its masks on the relief; ``sheet`` four views in one
picture; ``compare`` the same output of two builds with their difference, or of 3 to 8 builds side by
side (``others=["input"]`` is the height map the terrain imports). All of them add the numbers behind
the picture. ``stats`` returns numbers only. Pictures are also kept in
``SANDBOX_DIR\\<today>\\previews\\``.

Everything is drawn from the files Swarm wrote, at the width and relief of the terrain they came from.
Gaea's window is not used.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

import numpy as np
from mcp.server.mcpserver import Image, MCPServer
from pydantic import Field

from ..config import Config, get_config
from ..core import blender, geocam, imaging, render3d, similarity, tiles
from ..core import builddef as bd
from ..core import feedback as fb
from ..core import scale as sc
from ..core.errors import GaeaError
from ..core.images import read_sidecar
from ..core.sandbox import previews_dir
from ..core.serializer import read_terrain
from ..core.skeleton import asset
from ..core.swarm import ACTIVE, get_manager
from ..core.views import output_kinds
from ..strict import make_strict
from .common import failed, need, reply, require_gaea, size_lines, to_json

log = logging.getLogger("gaea_mcp.tools.preview")

PreviewAction = Literal["image", "stats", "render3d", "overlay", "sheet", "compare"]
PreviewMode = Literal["auto", "hillshade", "gray", "color", "similarity"]
SIZES = {"render3d": 768, "overlay": 768, "sheet": 1024, "compare": 1200}  # image: the config's size
MAX_OTHERS = 7
INPUT = "input"  # compare: the height map the terrain imports


def _kinds(terrain: Path) -> dict[str, str]:
    """Output file stem (lower case) -> "height" | "mask" | "color" (``views.output_kinds``)."""
    try:
        return output_kinds(read_terrain(terrain))
    except GaeaError:
        return {}


@dataclass
class Build:
    """The pictures of one build (or tiled logical outputs), or one picture given by path."""

    images: list[Path]
    kinds: dict[str, str]
    name: str  # used in preview file names
    label: str
    chosen: Path | None = None
    tile_sets: dict[Path, tiles.TileSet] = field(default_factory=dict, repr=False)
    full_sizes: dict[Path, tuple[int, int]] = field(default_factory=dict, repr=False)
    tile: tuple[int, int] | None = None
    cache: dict[Path, imaging.Loaded] = field(default_factory=dict, repr=False)

    def _probe_file(self, path: Path) -> Path:
        tset = self.tile_sets.get(path)
        if tset is None:
            return path
        return tset.tile_at(*self.tile) if self.tile is not None else tset.first_tile

    def kind(self, path: Path) -> str:
        known = self.kinds.get(path.stem.lower())
        if known == "mask" or (known is None and "mask" in path.stem.lower()):
            return "mask"
        if path in self.cache:
            return "color" if self.cache[path].is_color else "height"
        tset = self.tile_sets.get(path)
        if tset is not None and self.tile is None:
            return "color" if any(imaging.is_color_file(p) for p in tset.tiles.values()) else "height"
        return "color" if imaging.is_color_file(self._probe_file(path)) else "height"

    def load(self, path: Path) -> imaging.Loaded:
        if path not in self.cache:
            tset = self.tile_sets.get(path)
            if tset is None:
                self.cache[path] = imaging.load_image(path)
            elif self.tile is not None:
                self.cache[path] = imaging.load_image(tset.tile_at(*self.tile))
            else:
                loaded, full_wh = tiles.load_mosaic(tset)
                self.cache[path] = loaded
                self.full_sizes[path] = full_wh
        return self.cache[path]

    def scale_of(
        self, path: Path, width_m: float | None = None, relief_m: float | None = None
    ) -> sc.TerrainScale:
        base_scale = sc.for_output(self._probe_file(path), width_m, relief_m)
        tset = self.tile_sets.get(path)
        if tset is not None and self.tile is not None and width_m is None:
            return sc.TerrainScale(
                base_scale.width_m / tset.cols,
                base_scale.relief_m,
                base_scale.base_m,
                base_scale.source,
                f"tile [{self.tile[0]}, {self.tile[1]}] of {tset.cols}x{tset.rows}",
            )
        if tset is None and width_m is None:
            parsed = tiles.parse_tile_stem(path.stem)
            if parsed is not None:
                base_stem, tx, ty = parsed
                cols, rows = _single_tile_grid(path, base_stem)
                if cols >= 2:
                    return sc.TerrainScale(
                        base_scale.width_m / cols,
                        base_scale.relief_m,
                        base_scale.base_m,
                        base_scale.source,
                        f"tile [{tx}, {ty}] of {cols}x{rows}",
                    )
        return base_scale

    def preload(self, paths: list[Path]) -> None:
        """Read several pictures at once (a 4096 px PNG takes a while to unpack)."""
        missing = [p for p in dict.fromkeys(paths) if p not in self.cache and p not in self.tile_sets]
        if len(missing) > 1:
            with ThreadPoolExecutor(fb.WORKERS) as pool:
                self.cache.update(zip(missing, pool.map(imaging.load_image, missing), strict=True))

    def find(self, output: str) -> Path:
        key = output.replace("\\", "/").lower()
        if "/" in key:
            match = [
                p
                for p in self.images
                if p.as_posix().lower().endswith((f"/{key}", f"/{key}{p.suffix.lower()}"))
            ]
            match = match or [p for p in self.images if f"{key}_out" in p.as_posix().lower()]
            match = match or [p for p in self.images if key in p.as_posix().lower()]
        else:
            match = [p for p in self.images if key in (p.name.lower(), p.stem.lower())]
            # "Height" means Height_Out before Height_Deposits.
            match = match or [p for p in self.images if p.stem.lower() == f"{key}_out"]
            match = match or [p for p in self.images if key in p.stem.lower()]
        if not match:
            have = ", ".join(p.name for p in self.images)
            raise GaeaError("unknown_output", f"No output matches {output!r}", f"have: {have}")
        return match[0]

    def pick(self, output: str | None) -> Path:
        """The named output; without a name a height map first, then colour, then masks."""
        if output:
            return self.find(output)
        if self.chosen:
            return self.chosen
        order = {"height": 0, "color": 1, "mask": 2}
        return min(self.images, key=lambda p: (order[self.kind(p)], p.name))

    def of_kind(self, kind: str) -> list[Path]:
        return [p for p in self.images if self.kind(p) == kind]


def _pictures(folder: Path) -> list[Path]:
    return tiles.discover_image_files(folder)


def _single_tile_grid(path: Path, base_stem: str) -> tuple[int, int]:
    """Grid dimensions ``(cols, rows)`` for a single tile file, from sibling tiles or ``.build.terrain``."""
    _, sib_sets = tiles.group_outputs(tiles.discover_image_files(path.parent), path.parent, strict=False)
    for tset in sib_sets.values():
        if tset.base_stem.lower() == base_stem.lower() and tset.suffix.lower() == path.suffix.lower():
            return tset.cols, tset.rows
    doc = sc.terrain_of_build(path)
    if doc is not None:
        try:
            definition = asset(doc).get("BuildDefinition")
        except GaeaError:
            definition = None
        if isinstance(definition, dict):
            n = bd.get(definition, "NumberOfTiles")
            if isinstance(n, int) and not isinstance(n, bool) and n >= 2:
                return n, n
    return 1, 1


def _make_build(
    raw_images: list[Path],
    root: Path,
    kinds: dict[str, str],
    name: str,
    label: str,
    chosen: Path | None = None,
    tile: tuple[int, int] | None = None,
) -> Build:
    if chosen is not None:
        return Build([chosen], kinds, name, label, chosen)
    logical, tile_sets = tiles.group_outputs(raw_images, root, strict=tile is None)
    if tile is not None and not tile_sets:
        raise GaeaError(
            "not_tiled",
            f"{label} has no tiled outputs to select with tile={list(tile)}",
            "omit tile for single-image builds",
        )
    if tile is not None:
        name = f"{name}_y{tile[1]}_x{tile[0]}"
        label = f"{label} [tile {tile[0]}, {tile[1]}]"
    elif tile_sets:
        first_ts = next(iter(tile_sets.values()))
        label = f"{label} [{first_ts.cols}x{first_ts.rows} tiles]"
    return Build(logical, kinds, name, label, None, tile_sets, tile=tile)


def _from_path(text: str, tile: tuple[int, int] | None = None) -> Build:
    path = Path(text.strip().strip('"'))
    if not path.is_absolute():
        raise GaeaError("bad_path", f"{path} is not a full path", "pass a full path, or job")
    folder = sc.build_root_of(path) if path.is_dir() else sc.build_root_of(path.parent)
    if path.is_dir():
        raw = _pictures(path)
        if not raw:
            raise GaeaError(
                "no_outputs", f"{path} holds no pictures", "pass a build folder or an output file"
            )
        doc = sc.terrain_of_build(folder)
        kinds = output_kinds(doc) if doc is not None else {}
        return _make_build(raw, path, kinds, path.name, path.name, None, tile=tile)
    if not path.is_file():
        raise GaeaError("file_not_found", f"{path} not found", "check the file path")
    doc = sc.terrain_of_build(folder)
    kinds = output_kinds(doc) if doc is not None else {}
    parsed = tiles.parse_tile_stem(path.stem)
    if parsed is not None:
        kinds.setdefault(path.stem.lower(), kinds.get(parsed[0].lower(), "height"))
    images = sorted({path, *_pictures(path.parent)}) if doc is not None and parsed is None else [path]
    return Build(images, kinds, folder.name, folder.name, path)


def open_build(job: str | None, file: str | None, tile: tuple[int, int] | None = None) -> Build:
    if file:
        return _from_path(file, tile=tile)
    manager = get_manager()
    jobs = manager.all()
    if job is None and not jobs:
        raise GaeaError("missing_argument", "preview needs job or file", "pass the job id build returned")
    found = manager.get(job) if job else jobs[-1]
    if found.state in ACTIVE:
        raise GaeaError("job_not_finished", f"{found.id} is {found.state}", f"jobs status job={found.id}")
    raw = [Path(p) for p in found.outputs if Path(p).suffix.lower() in imaging.IMAGE_SUFFIXES]
    if not raw:
        raise GaeaError(
            "no_outputs", f"{found.id} ({found.state}) has no image outputs", f"jobs report job={found.id}"
        )
    root = Path(found.buildpath)
    folder = root.name
    label = f"{folder} [{found.label}]" if found.label else folder
    return _make_build(raw, root, _kinds(Path(found.terrain)), folder, label, tile=tile)


def pick_output(job: str | None, file: str | None, output: str | None) -> tuple[Path, str | None, str]:
    """The image to show: (path, kind from the terrain's export marks, a short name for the preview)."""
    if file and not Path(file.strip().strip('"')).is_dir():
        found = _from_path(file)
        path = found.chosen or found.images[0]
        return path, found.kinds.get(path.stem.lower()), found.name
    build = open_build(job, file)
    chosen = build.pick(output)
    return chosen, build.kinds.get(chosen.stem.lower()), build.name


def _layer(build: Build, path: Path, width_m: float | None = None, relief_m: float | None = None) -> fb.Layer:
    loaded = build.load(path)
    kind = build.kind(path)
    if kind == "color" and not loaded.is_color:
        kind = "height"  # a grey picture stored as RGB
    scale = build.scale_of(path, width_m, relief_m)
    return fb.Layer(path.stem.removesuffix("_Out"), kind, loaded.data, scale, path, build.label)


def _height(build: Build, output: str | None, width_m: float | None, relief_m: float | None) -> fb.Layer:
    """The height map a relief picture is made from."""
    if output:
        path = build.find(output)
    elif build.chosen and build.kind(build.chosen) == "height":
        path = build.chosen
    else:
        path = next(iter(build.of_kind("height")), None)
    if path is None or build.kind(path) != "height":
        raise GaeaError(
            "no_height_map",
            f"{path.name if path else build.name} is not a height map",
            "pass output=<a height output>; have: " + ", ".join(p.name for p in build.images),
        )
    return _layer(build, path, width_m, relief_m)


def _masks(build: Build, names: list[str] | None) -> list[fb.Layer]:
    paths = [build.find(n) for n in names] if names else build.of_kind("mask")
    if not names and len(paths) > fb.MAX_MASKS:
        raise GaeaError(
            "too_many_masks",
            f"{len(paths)} masks in this build, at most {fb.MAX_MASKS} fit in one picture",
            "pass masks=[…]: " + ", ".join(p.stem for p in paths),
        )
    build.preload(paths)
    return [_layer(build, p) for p in dict.fromkeys(paths)]


def _keep(cfg: Config, name: str, picture: np.ndarray, size: int, png: bool) -> tuple[list[str], Image]:
    """Encode a picture, keep it in today's previews (never over another one); returns lines and image."""
    data, width, height = imaging.encode(picture, size, png, quality=85)
    suffix = ".png" if png else ".jpg"
    folder = previews_dir(cfg)
    target, number = folder / f"{name}_{width}{suffix}", 2
    while target.exists() and target.read_bytes() != data:
        target = folder / f"{name}_{width}_{number}{suffix}"
        number += 1
    if not target.exists():
        target.write_bytes(data)
    kind = "png" if png else "jpeg"
    return [f"saved: {target} ({width}x{height})"], Image(data=data, format=kind)


# -- numbers ---------------------------------------------------------------------------------------


def _mask_line(row: dict[str, Any]) -> str:
    extra = f", shown x{row['gain']:g} brighter" if row.get("gain", 1.0) > 1 else ""
    return (
        f"{row['name']}: {row['cover_50_pct']:g}% at 0.5 or above, {row['cover_10_pct']:g}% at 0.1 or above, "
        f"mean {row['mean']:g}{extra}"
    )


def _measure(layer: fb.Layer) -> tuple[dict[str, Any], list[str]]:
    if layer.kind == "mask":
        found = imaging.mask_stats(layer.data)
        return found, imaging.mask_warnings(found)
    if layer.kind == "color":
        found = imaging.color_stats(layer.data)
        return found, imaging.color_warnings(found)
    found = imaging.stats(layer.data, layer.scale)
    return found, imaging.stats_warnings(found)


def _number_lines(layer: fb.Layer, found: dict[str, Any]) -> list[str]:
    spread = " ".join(f"p{q} {found[f'p{q}']:g}" for q in imaging.PERCENTILES)
    if layer.kind == "mask":
        return [
            f"coverage: {found['cover_10_pct']:g}% at 0.1 or above, {found['cover_50_pct']:g}% at 0.5, "
            f"{found['cover_90_pct']:g}% at 0.9",
            f"min {found['min']:g} max {found['max']:g} mean {found['mean']:g} | {spread}",
            f"at 0: {found['at_zero_pct']:g}%, at 1: {found['at_one_pct']:g}%",
        ]
    if layer.kind == "color":
        return [
            f"mean rgb {found['mean_rgb']}, brightness {found['mean']:g}, variation {found['variation']:g}",
            f"brightness {spread}",
            f"black {found['black_pct']:g}%, white {found['white_pct']:g}%",
        ]
    base = layer.scale.base_m
    span = ""
    if base is not None:
        low, high = (base + found[k] * layer.scale.relief_m for k in ("min", "max"))
        span = f", altitude {low:.1f} to {high:.1f} m"
    return [
        f"scale: {layer.scale.text()}",
        f"min {found['min']:g} max {found['max']:g} mean {found['mean']:g} range {found['range']:g} "
        f"= {found['relief_used_m']:g} m{span}",
        spread,
        f"at 0: {found['at_zero_pct']:g}%, at 1: {found['at_one_pct']:g}%",
        f"slope: mean {found['mean_slope_deg']:g}, p95 {found['p95_slope_deg']:g}, "
        f"max {found['max_slope_deg']:g} deg, flat {found['flat_pct']:g}%",
    ]


def _short(layer: fb.Layer, found: dict[str, Any]) -> str:
    if layer.kind == "mask":
        return _mask_line({"name": layer.name, **found})
    if layer.kind == "color":
        return f"{layer.name}: colour, mean rgb {found['mean_rgb']}, variation {found['variation']:g}"
    return (
        f"{layer.name}: height {found['min']:g} to {found['max']:g} ({found['relief_used_m']:g} m), "
        f"slope mean {found['mean_slope_deg']:g} max {found['max_slope_deg']:g} deg"
    )


def _stats(build: Build, output: str | None, detail: bool, width: float | None, relief: float | None) -> str:
    if output and output.lower() == "all":

        def one(path: Path) -> tuple[dict[str, Any], str]:
            tsets = {path: build.tile_sets[path]} if path in build.tile_sets else {}
            alone = Build([path], build.kinds, build.name, build.label, tile_sets=tsets, tile=build.tile)
            layer = _layer(alone, path, width, relief)
            found, warnings = _measure(layer)
            line = _short(layer, found) + (f" | warning: {warnings[0]}" if warnings else "")
            return {"file": str(path), "kind": layer.kind, **found, "warnings": warnings}, line

        with ThreadPoolExecutor(fb.WORKERS) as pool:
            measured = list(pool.map(one, build.images))
        rows, lines = [row for row, _ in measured], [line for _, line in measured]
        return to_json(rows) if detail else reply([f"{len(rows)} outputs of {build.label}:", *lines])
    path = build.pick(output)
    layer = _layer(build, path, width, relief)
    found, warnings = _measure(layer)
    high, wide = layer.data.shape[:2]
    full_wh = build.full_sizes.get(path)
    tset = build.tile_sets.get(path)
    if detail:
        scale = {
            "width_m": layer.scale.width_m,
            "relief_m": layer.scale.relief_m,
            "base_altitude_m": layer.scale.base_m,
            "source": layer.scale.source,
        }
        head: dict[str, Any] = {
            "file": str(path),
            "kind": layer.kind,
            "width": full_wh[0] if full_wh else wide,
            "height": full_wh[1] if full_wh else high,
            "scale": scale,
        }
        if tset is not None and build.tile is None:
            head["tiles"] = [tset.cols, tset.rows]
            head["mosaic_px"] = [wide, high]
        return to_json({**head, **found, "warnings": warnings})
    source = build.load(path).source
    if full_wh and tset is not None and build.tile is None:
        dims = f"{full_wh[0]}x{full_wh[1]} ({tset.cols}x{tset.rows} tiles, measured on {wide}x{high} mosaic)"
    else:
        dims = f"{wide}x{high}"
    lines = [f"{path.name}: {dims} {source}, {layer.kind}", *_number_lines(layer, found)]
    return reply([*lines, *(f"warning: {w}" for w in warnings)])


# -- pictures --------------------------------------------------------------------------------------


def _image(
    cfg: Config,
    build: Build,
    output: str | None,
    size: int | None,
    png: bool,
    mode: str,
    width_m: float | None,
    relief_m: float | None,
) -> list[Any]:
    layer = _layer(build, build.pick(output), width_m, relief_m)
    assert layer.path is not None
    loaded = build.load(layer.path)
    if mode == "auto" and layer.kind == "mask":
        mode = "gray"
    shown = "colour" if loaded.is_color and mode in ("auto", "color") else "mask"
    if shown == "mask" and mode in ("auto", "hillshade"):
        shown = "hillshade"
    side = size or cfg.preview_size
    if shown == "hillshade":  # averaged down first: shading a 4096 map to show 512 px is wasted work
        small = fb.fit(layer.gray, fb.inside(layer.data, min(2 * side, 2048)))
        loaded = imaging.Loaded(small, loaded.source, 1)
    lines, image = _keep(
        cfg,
        f"{build.name}__{layer.path.stem}",
        imaging.render(loaded, mode, layer.scale),
        side,
        png,
    )
    high, wide = layer.data.shape[:2]
    head = f"{layer.path.name} ({wide}x{high} {loaded.source}) as {shown}"
    found, warnings = _measure(layer)
    about = [f"scale: {layer.scale.text()}"] if shown == "hillshade" else [_short(layer, found)]
    notes = [f"warning: {w}" for w in warnings]
    return [reply([head, *about, *lines, *notes, *size_lines(cfg)]), image]


def _drape(
    build: Build, height: fb.Layer, wanted: str, masks: list[str] | None
) -> tuple[np.ndarray | None, str, list[dict[str, Any]]]:
    """The colours laid over a 3D view: (sRGB 0..1 or None for plain relief, its name, mask numbers)."""
    if wanted == "none":
        return None, "plain relief", []
    side = fb.inside(height.data, render3d.MAX_GRID)
    if wanted == "masks" or (wanted == "auto" and masks):
        flat = np.full((side[1], side[0]), 0.72, dtype=np.float32)
        picture, rows = fb.paint(flat, _masks(build, masks))
        return picture, "masks", rows
    if wanted == "auto":
        path = next(iter(build.of_kind("color")), None)
        if path is None:
            return None, "plain relief", []
    else:
        path = build.find(wanted)
    layer = _layer(build, path)
    return fb.fit(layer.data, side), layer.name, []


def _render3d(
    cfg: Config,
    build: Build,
    height: fb.Layer,
    size: int,
    png: bool,
    drape: str,
    masks: list[str] | None,
    camera: render3d.Camera,
    sun: render3d.Sun,
    exaggeration: float,
    gps_info: dict[str, Any] | None = None,
) -> list[Any]:
    colors, name, rows = _drape(build, height, drape, masks)
    shape = (size, round(size * 0.625))
    picture, info = render3d.render(height.data, height.scale, colors, camera, sun, shape, exaggeration)
    if rows:
        picture = np.vstack([picture, fb.mask_legend(size, rows)])
    lines, image = _keep(cfg, f"{build.name}__3d", picture, max(picture.shape[:2]), png)
    eye = info["eye_m"]
    if camera.eye is not None:
        place = f"camera in the terrain at {camera.eye}, {camera.eye_height_m:g} m above ground"
    else:
        place = f"camera at bearing {camera.azimuth:g}, {camera.elevation:g} deg up, zoom {camera.zoom:g}"
    text = [
        f"{height.name} in 3D with {name}, looking towards {info['looking_deg']:g} deg (0 = top of the map)",
        f"{place}; eye at {eye[0]:g} m east, {eye[1]:g} m north, {eye[2]:g} m up",
        f"scale: {height.scale.text()}",
        f"vertical exaggeration x{exaggeration:g}" if exaggeration != 1.0 else "",
        (
            f"gps camera: EPSG:{gps_info['epsg']} ({gps_info['easting']:g}, {gps_info['northing']:g}) -> "
            f"houdini (tx={gps_info['houdini']['tx']:g}, tz={gps_info['houdini']['tz']:g}, "
            f"ry={gps_info['houdini']['ry_deg']:g}); "
            f"blender (x={gps_info['blender']['x_m']:g}, y={gps_info['blender']['y_m']:g}, "
            f"rot_z={gps_info['blender']['rot_z_deg']:g})"
        )
        if gps_info is not None
        else "",
        *(_mask_line(r) for r in rows),
        *lines,
        "warning: the terrain fills little of the picture: move the camera"
        if info["terrain_pct"] < 10
        else "",
        *(f"warning: {w}" for w in _measure(height)[1]),
    ]
    return [reply([*text, *size_lines(cfg)]), image]


def _overlay(
    cfg: Config, build: Build, base: fb.Layer, masks: list[str] | None, size: int, png: bool
) -> list[Any]:
    layers = _masks(build, masks)
    picture, rows = fb.overlay(base, layers, size)
    lines, image = _keep(cfg, f"{build.name}__overlay", picture, max(picture.shape[:2]), png)
    shared = [f"overlap: {a} and {b} on {pct:g}% of the terrain" for a, b, pct in fb.overlaps(layers)[:3]]
    notes = [f"warning: {r['name']}: {w}" for r in rows for w in imaging.mask_warnings(r)]
    head = f"{len(rows)} masks over {base.name}, north up"
    return [reply([head, *(_mask_line(r) for r in rows), *shared, *lines, *notes, *size_lines(cfg)]), image]


def _sheet(
    cfg: Config,
    build: Build,
    height: fb.Layer,
    masks: list[str] | None,
    size: int,
    png: bool,
    camera: render3d.Camera,
    sun: render3d.Sun,
) -> list[Any]:
    path = next(iter(build.of_kind("color")), None)
    color = _layer(build, path) if path else None
    layers = _masks(build, masks)
    picture, rows, _ = fb.sheet(height, color, layers, size, camera, sun)
    lines, image = _keep(cfg, f"{build.name}__sheet", picture, max(picture.shape[:2]), png)
    found, warnings = _measure(height)
    if color:
        warnings += [f"{color.name}: {w}" for w in _measure(color)[1]]
    warnings += [f"{r['name']}: {w}" for r in rows for w in imaging.mask_warnings(r)]
    text = [f"sheet of {build.label}", f"scale: {height.scale.text()}", _short(height, found)]
    text += [*(_mask_line(r) for r in rows), *lines, *(f"warning: {w}" for w in warnings)]
    return [reply([*text, *size_lines(cfg)]), image]


def _difference_lines(a: fb.Layer, b: fb.Layer, n: dict[str, Any]) -> list[str]:
    if n["identical"]:
        lines = ["identical: every compared pixel is the same"]
    elif n["kind"] == "height":
        lines = [
            f"B - A: mean {n['mean_m']:g} m, rms {n['rms_m']:g} m, raised up to {n['max_raised_m']:g} m, "
            f"lowered up to {n['max_lowered_m']:g} m",
            f"half of the terrain moved less than {n['p50_abs_m']:g} m, 95% less than {n['p95_abs_m']:g} m; "
            f"{n['changed_pct']:g}% by more than {n['changed_from_m']:g} m",
        ]
        if "raised_m3" in n:
            lines.append(f"volume: +{n['raised_m3']:,} m3, -{n['lowered_m3']:,} m3")
    elif n["kind"] == "mask":
        first, second = n["cover_50_pct"]
        lines = [
            f"coverage at 0.5: {first:g}% -> {second:g}% (+{n['gained_pct']:g}, -{n['lost_pct']:g})",
            f"agreement (intersection / union): {n['overlap_iou']}, mean difference {n['mean_abs']:g}",
        ]
    else:
        lines = [
            f"mean difference {n['mean_diff_255']:g} of 255, largest {n['max_diff_255']}",
            f"changed: {n['changed_pct']:g}% of the pixels",
        ]
    if a.kind == "height":
        lines.append(f"scale A: {a.scale.text()}")
        if not n["same_scale"]:
            lines += [f"scale B: {b.scale.text()}", "warning: different scales, compared in metres"]
        if (a.scale.base_m is None) != (b.scale.base_m is None):
            lines.append("warning: only one build knows its altitude; heights are compared from 0")
    if n["resampled"]:
        size = "x".join(str(v) for v in n["compared_px"])
        lines.append(f"note: different sizes, compared at {size}: some of the difference comes from that")
    return lines


def _compare(
    cfg: Config,
    build: Build,
    others: list[str],
    output: str | None,
    size: int,
    png: bool,
    detail: bool,
    solid: bool,
    camera: render3d.Camera,
    sun: render3d.Sun,
    width_m: float | None,
    relief_m: float | None,
    mode: str = "auto",
) -> Any:
    def is_path(text: str) -> bool:
        return Path(text.strip().strip('"')).is_absolute()

    layers = [_layer(build, build.pick(output), width_m, relief_m)]
    build.cache.clear()
    assert layers[0].path is not None
    wanted = output or layers[0].path.name  # the same output of the other builds
    for ref in others:
        if ref.strip().lower() == INPUT:  # what the graph did to its source: the source comes first
            layers.insert(0, _source_layer(layers[0]))
            continue
        found = open_build(None, ref) if is_path(ref) else open_build(ref, None)
        path = found.chosen or found.find(wanted)
        layers.append(_layer(found, path, width_m, relief_m))
        found.cache.clear()
    if mode == "similarity":
        if any(layer.kind != "height" for layer in layers):
            raise GaeaError(
                "similarity_requires_height",
                "similarity compare requires height maps",
                "pass output=<a height output>",
            )
        ref_layer, cand_layers = layers[0], layers[1:]

        def _display_label(layer: fb.Layer) -> str:
            same = sum(other.source == layer.source for other in layers) > 1
            if layer.path is not None and same:
                return layer.path.name
            return layer.source

        ref_label = _display_label(ref_layer)
        cand_labels = [_display_label(c) for c in cand_layers]
        ranked = similarity.rank_candidates(
            (ref_label, ref_layer.gray, ref_layer.scale),
            [(lbl, c.gray, c.scale) for lbl, c in zip(cand_labels, cand_layers, strict=True)],
        )
        if detail:
            return to_json(
                {
                    "reference": str(ref_layer.path),
                    "label": ref_label,
                    "scale": {"width_m": ref_layer.scale.width_m, "relief_m": ref_layer.scale.relief_m},
                    "rankings": [
                        {
                            "rank": r["rank"],
                            "file": str(cand_layers[r["index"]].path),
                            "label": r["label"],
                            "score": r["score"],
                            "components": r["components"],
                            "same_scale": r["same_scale"],
                            "same_resolution": r["same_resolution"],
                            "warnings": r["warnings"],
                        }
                        for r in ranked
                    ],
                }
            )
        ordered = [ref_layer, *(cand_layers[r["index"]] for r in ranked)]
        picture = (
            fb.compare(ordered[0], ordered[1], size)[0]
            if len(ordered) == 2
            else fb.contact(ordered, size, True, camera, sun)
        )
        text = [f"similarity to {ref_label} ({len(ranked)} candidate(s), ranked best first):"]
        for r in ranked:
            c = r["components"]
            line = (
                f"#{r['rank']} {r['label']}: score {r['score']:.3f} "
                f"(elev {c['elevation']:.2f}, slope {c['slope']:.2f}, rough {c['roughness']:.2f}, "
                f"spec {c['spectrum']:.2f}, orient {c['orientation']:.2f}, pol {c['polarity']:.2f})"
            )
            text.append(line)
            for w in r["warnings"]:
                text.append(f"warning ({r['label']}): {w}")
        lines, image = _keep(
            cfg, f"{build.name}__similarity_{ref_layer.name}", picture, max(picture.shape[:2]), png
        )
        return [reply([*text, *lines, *size_lines(cfg)]), image]
    if len(layers) == 2:
        a, b = layers
        picture, numbers = fb.compare(a, b, size)
        if detail:
            return to_json({"a": str(a.path), "b": str(b.path), **numbers})
        head = [
            f"A = {a.source}: {a.path.name if a.path else a.name}",
            f"B = {b.source}: {b.path.name if b.path else b.name}",
        ]
        text = [*head, *_difference_lines(a, b, numbers)]
    else:
        if len({layer.kind for layer in layers}) > 1:
            raise GaeaError("different_kinds", "The outputs are of different kinds", "pass output=<name>")
        rows = [(layer, _measure(layer)[0]) for layer in layers]
        if detail:
            return to_json([{"file": str(x.path), "label": x.source, **found} for x, found in rows])
        picture = fb.contact(layers, size, solid, camera, sun)
        text = [f"{len(layers)} builds, {layers[0].name}, row by row:"]
        text += [f"{x.source}: {_short(x, found).split(': ', 1)[1]}" for x, found in rows]
    lines, image = _keep(cfg, f"{build.name}__compare_{layers[0].name}", picture, max(picture.shape[:2]), png)
    return [reply([*text, *lines, *size_lines(cfg)]), image]


def _source_layer(built: fb.Layer) -> fb.Layer:
    """The height map a build imports, at the build's own scale (0..1 is the same span of metres)."""
    assert built.path is not None
    path = sc.input_of_build(built.path.parent)
    if path is None or path.suffix.lower() not in imaging.IMAGE_SUFFIXES or built.kind != "height":
        raise GaeaError(
            "no_input",
            "This build has no imported height map to compare with",
            "compare a height output of a terrain with an Import node, or pass a path in others",
        )
    data = imaging.load_image(path).data
    return fb.Layer(path.stem, "height", data, built.scale, path, f"input {path.name}")


def _pair(value: list[float] | None, name: str) -> tuple[float, float] | None:
    if value is None:
        return None
    if len(value) != 2 or not all(0.0 <= v <= 1.0 for v in value):
        raise GaeaError("bad_camera", f"{name} {value}", f"{name}=[x, y] as 0..1 from the top-left corner")
    return float(value[0]), float(value[1])


def _tile_pair(value: list[int] | None) -> tuple[int, int] | None:
    if value is None:
        return None
    if len(value) != 2 or not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in value):
        raise GaeaError("bad_tile", f"tile {value}", "tile=[x, y] as 0-based non-negative integers")
    return int(value[0]), int(value[1])


def make_preview(
    action: str,
    job: str | None = None,
    file: str | None = None,
    output: str | None = None,
    size: int | None = None,
    png: bool = False,
    mode: str = "auto",
    detail: bool = False,
    masks: list[str] | None = None,
    others: list[str] | None = None,
    drape: str = "auto",
    azimuth: float = 200.0,
    elevation: float = 30.0,
    zoom: float = 1.0,
    target: list[float] | None = None,
    eye: list[float] | None = None,
    eye_height_m: float = 30.0,
    sun: list[float] | None = None,
    exaggeration: float = 1.0,
    width_m: float | None = None,
    relief_m: float | None = None,
    gps: list[float] | None = None,
    tile: list[int] | None = None,
) -> Any:
    cfg = get_config()
    if action == "compare":
        need(job or file, "job or file (the first build)", action)
        need(others, "others (the builds to compare it with)", action)
    if sun is not None and (len(sun) != 2 or not 0.0 <= sun[0] <= 360.0 or not 3.0 <= sun[1] <= 90.0):
        raise GaeaError("bad_sun", f"sun {sun}", "sun=[azimuth 0..360, altitude 3..90]")
    if gps is not None and action != "render3d":
        raise GaeaError(
            "bad_arguments",
            f"gps is only supported with action='render3d' (got action={action!r})",
            "pass action='render3d' when using gps=[lat, lon]",
        )
    if gps is not None and eye is not None:
        raise GaeaError(
            "bad_arguments",
            "Cannot combine gps with eye; pass either gps=[lat, lon] or eye=[x, y]",
            "omit eye when using gps",
        )
    if gps is not None and target is not None:
        raise GaeaError(
            "bad_arguments",
            "Cannot combine gps with target; pass either gps=[lat, lon] with azimuth or target=[x, y]",
            "omit target when using gps",
        )
    light = render3d.Sun(*sun) if sun else render3d.Sun()
    middle = _pair(target, "target") or (0.5, 0.5)
    build = open_build(job, file, tile=_tile_pair(tile))
    eye_pair = _pair(eye, "eye")
    gps_info: dict[str, Any] | None = None
    if gps is not None:
        if len(gps) != 2:
            raise GaeaError("bad_gps", f"gps {gps}", "pass gps=[lat, lon]")
        probe = build.pick(output)
        root = sc.build_root_of(build._probe_file(probe))
        source_dem = sc.input_of_build(root)
        meta = (read_sidecar(source_dem) if source_dem else None) or {}
        if meta.get("has_rotation"):
            raise GaeaError(
                "rotated_raster",
                "Cannot place GPS camera on a rotated GeoTIFF raster",
                "north-up reproject the DEM before importing",
            )
        origin_meta = blender._origin(root, build.scale_of(probe, width_m, relief_m))
        if "epsg" not in origin_meta:
            raise GaeaError(
                "no_georef",
                "Build has no projected GeoTIFF sidecar for GPS camera placement",
                "run images(action='prepare', kind='dem') on a projected GeoTIFF first",
            )
        w_px, h_px = meta["raster_px"]
        spacing = meta["pixel_spacing"]
        dem_width_m = float(meta.get("auto_width_m") or (w_px * abs(float(spacing[0]))))
        # images prepare kind=dem crops rectangular DEMs to a centered square of auto_width_m.
        dem_height_m = dem_width_m if meta.get("auto_width_m") else float(h_px * abs(float(spacing[1])))
        origin_meta["width_m"] = dem_width_m
        origin_meta["height_m"] = dem_height_m
        gps_info = geocam.gps_to_scene_camera(gps[0], gps[1], azimuth, origin_meta, eye_height_m)
        if not gps_info["inside_tile"]:
            raise GaeaError(
                "gps_outside_tile",
                f"GPS ({gps[0]}, {gps[1]}) maps to u={gps_info['eye'][0]:.3f}, "
                f"v={gps_info['eye'][1]:.3f}, which is outside this DEM tile",
                "check the coordinates or import a tile covering that location",
            )
        eye_pair = (float(gps_info["eye"][0]), float(gps_info["eye"][1]))
        middle = (float(gps_info["target"][0]), float(gps_info["target"][1]))
    camera = render3d.Camera(azimuth, elevation, zoom, middle, eye_pair, eye_height_m)
    if action == "stats":
        return _stats(build, output, detail, width_m, relief_m)
    if action == "image":
        if mode == "similarity":
            raise GaeaError(
                "bad_mode",
                "mode='similarity' is only for preview compare",
                "use auto, hillshade, gray or color for preview image",
            )
        return _image(cfg, build, output, size, png, mode, width_m, relief_m)
    size = size or SIZES[action]
    if action == "compare":
        solid = mode == "auto"
        return _compare(
            cfg, build, others or [], output, size, png, detail, solid, camera, light, width_m, relief_m, mode
        )
    if action == "overlay" and output and build.kind(build.find(output)) == "color":
        return _overlay(cfg, build, _layer(build, build.find(output)), masks, size, png)
    if action == "sheet" and len(build.images) <= fb.MAX_MASKS + 2:
        build.preload(build.images)
    height = _height(build, output, width_m, relief_m)
    if action == "overlay":
        return _overlay(cfg, build, height, masks, size, png)
    if action == "sheet":
        return _sheet(cfg, build, height, masks, size, png, camera, light)
    return _render3d(cfg, build, height, size, png, drape, masks, camera, light, exaggeration, gps_info)


def register(mcp: MCPServer) -> None:
    """Register the ``preview`` tool on ``mcp``."""

    @mcp.tool(name="preview", structured_output=False)
    def preview(
        action: Annotated[
            PreviewAction, Field(description="image | stats | render3d | overlay | sheet | compare")
        ],
        job: Annotated[
            str | None, Field(max_length=20, description="build job id; default: the newest")
        ] = None,
        file: Annotated[
            str | None, Field(max_length=260, description="path of an output image or build folder instead")
        ] = None,
        output: Annotated[
            str | None,
            Field(max_length=80, description="which output, e.g. Flow or Color_Out; stats: all = every one"),
        ] = None,
        size: Annotated[
            int | None,
            Field(ge=64, le=2048, description="width in px; default 512, 768 (3D, overlay), 1024+ (sheets)"),
        ] = None,
        png: Annotated[bool, Field(description="PNG instead of JPEG")] = False,
        mode: Annotated[
            PreviewMode,
            Field(
                description="image: auto | hillshade | gray | color; compare: auto | hillshade | similarity"
            ),
        ] = "auto",
        detail: Annotated[bool, Field(description="stats, compare: JSON numbers, no picture")] = False,
        masks: Annotated[
            list[str] | None, Field(max_length=6, description="overlay, sheet, render3d: which mask outputs")
        ] = None,
        others: Annotated[
            list[str] | None,
            Field(
                min_length=1,
                max_length=MAX_OTHERS,
                description="compare: job ids, paths, or input = the imported DEM",
            ),
        ] = None,
        drape: Annotated[
            str, Field(max_length=80, description="render3d colours: auto | none | masks | an output name")
        ] = "auto",
        azimuth: Annotated[
            float, Field(ge=0, le=360, description="3D: bearing the camera stands at (0 = top of the map)")
        ] = 200.0,
        elevation: Annotated[float, Field(ge=5, le=55, description="3D: camera height in degrees")] = 30.0,
        zoom: Annotated[float, Field(ge=0.5, le=20, description="3D: closer to target")] = 1.0,
        target: Annotated[
            list[float] | None, Field(min_length=2, max_length=2, description="3D: look at [x, y], 0..1")
        ] = None,
        eye: Annotated[
            list[float] | None,
            Field(min_length=2, max_length=2, description="3D: stand in the terrain at [x, y], 0..1"),
        ] = None,
        eye_height_m: Annotated[
            float, Field(ge=1, le=5000, description="3D with eye: metres above ground")
        ] = 30.0,
        sun: Annotated[
            list[float] | None, Field(min_length=2, max_length=2, description="3D: [azimuth, altitude]")
        ] = None,
        exaggeration: Annotated[
            float, Field(ge=0.1, le=10, description="render3d: vertical, 1 = true")
        ] = 1.0,
        width_m: Annotated[
            float | None, Field(gt=0, description="terrain width if the build does not know it (+ relief_m)")
        ] = None,
        relief_m: Annotated[float | None, Field(gt=0, description="metres between height 0 and 1")] = None,
        gps: Annotated[
            list[float] | None,
            Field(
                min_length=2,
                max_length=2,
                description="render3d: place camera at WGS84 [lat, lon] using DEM georeference",
            ),
        ] = None,
        tile: Annotated[
            list[int] | None,
            Field(min_length=2, max_length=2, description="tiled build: inspect single 0-based tile [x, y]"),
        ] = None,
    ) -> list[Any] | str:
        """See a build: image, render3d (perspective), overlay (masks on relief), sheet (4 views), compare (before/after, sweeps), or stats (numbers)."""  # noqa: E501

        def work() -> Any:
            return make_preview(
                action, job, file, output, size, png, mode, detail, masks, others, drape, azimuth, elevation,
                zoom, target, eye, eye_height_m, sun, exaggeration, width_m, relief_m, gps, tile,
            )  # fmt: skip

        log.info("preview action=%s", action)
        try:
            require_gaea()
            return work()
        except Exception as exc:  # noqa: BLE001 - a tool never raises
            return failed("preview", action, exc)

    make_strict(mcp, "preview")
