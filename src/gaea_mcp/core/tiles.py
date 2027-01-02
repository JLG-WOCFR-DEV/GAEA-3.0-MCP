"""Tiled build output discovery, coordinate filtering, and low-memory mosaic loading.

Gaea 3 ``CroppedTiles`` (and Gaea 2 ``Split``) write one file per tile using ``_y<Y>_x<X>`` (default) or
``_x<X>_y<Y>`` suffixes, optionally nested inside per-node subdirectories (``OrganizeFiles: NodeSubFolder``).
Row ``y = 0`` is the north (top) edge and column ``x = 0`` is the west (left) edge.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import feedback as fb
from . import imaging
from .errors import GaeaError
from .swarm import BUILD_ARTIFACTS_DIR, SIDE_FILES

_TILE_YX = re.compile(r"^(?P<base>.+)_y(?P<y>\d+)_x(?P<x>\d+)$", re.IGNORECASE)
_TILE_XY = re.compile(r"^(?P<base>.+)_x(?P<x>\d+)_y(?P<y>\d+)$", re.IGNORECASE)
MOSAIC_MAX_SIDE = 2048


def parse_tile_stem(stem: str) -> tuple[str, int, int] | None:
    """Return ``(base_stem, x, y)`` if ``stem`` ends with ``_y<Y>_x<X>`` or ``_x<X>_y<Y>``."""
    match = _TILE_YX.match(stem) or _TILE_XY.match(stem)
    if not match:
        return None
    return match.group("base"), int(match.group("x")), int(match.group("y"))


def discover_image_files(folder: Path) -> list[Path]:
    """All image outputs inside ``folder`` (including ``NodeSubFolder`` sub-folders, excluding cache)."""
    if not folder.is_dir():
        return []
    found: list[Path] = []
    for path in folder.rglob("*"):
        if not path.is_file():
            continue
        rel_parts = [p.lower() for p in path.relative_to(folder).parts]
        if BUILD_ARTIFACTS_DIR in rel_parts or "converted" in rel_parts:
            continue
        if path.name in SIDE_FILES or path.suffix.lower() not in imaging.IMAGE_SUFFIXES:
            continue
        found.append(path)
    return sorted(found)


@dataclass(frozen=True)
class TileSet:
    """A logical output layer composed of an ``N_x × N_y`` grid of tile image files."""

    base_stem: str
    suffix: str
    folder: Path
    tiles: dict[tuple[int, int], Path]  # 0-based (x, y) -> file path
    raw_xs: tuple[int, ...]
    raw_ys: tuple[int, ...]
    cols: int
    rows: int
    subfolder: Path = Path()  # folder of the tiles relative to ``folder`` (``NodeSubFolder`` builds)

    @property
    def virtual_path(self) -> Path:
        """Synthetic path ``<build_folder>/<subfolder>/<base_stem><suffix>`` for matching and labels."""
        return self.folder / self.subfolder / f"{self.base_stem}{self.suffix}"

    @property
    def first_tile(self) -> Path:
        return next(iter(self.tiles.values()))

    def tile_at(self, x: int, y: int) -> Path:
        found = self.tiles.get((x, y))
        if found is None:
            known = ", ".join(f"[{cx}, {cy}]" for cx, cy in sorted(self.tiles))
            raise GaeaError(
                "unknown_tile",
                f"No tile [{x}, {y}] in {self.base_stem} ({self.cols}x{self.rows})",
                f"available 0-based [x, y]: {known}",
            )
        return found


def group_outputs(
    files: Sequence[Path], build_root: Path, strict: bool = True
) -> tuple[list[Path], dict[Path, TileSet]]:
    """Collapse tiled files into one ``virtual_path`` per logical layer while keeping untiled paths.

    Returns ``(logical_paths, virtual_path -> TileSet)``. A group only counts as tiled when at least 2
    distinct tile coordinates share the same ``(folder, base_stem, suffix)``: two nodes that export the
    same file name into different ``NodeSubFolder`` folders stay separate layers.

    With ``strict`` (the default) a grid with a missing tile is refused (``missing_tiles``): a mosaic
    must never show columns side by side that are not neighbours, or draw a missing tile as flat ground.
    Pass ``strict=False`` to inspect the tiles that exist (single-tile access).
    """
    buckets: dict[tuple[Path, str, str], list[tuple[str, int, int, Path]]] = {}
    singles: list[Path] = []
    for path in files:
        parsed = parse_tile_stem(path.stem)
        if parsed is None:
            singles.append(path)
            continue
        base, tx, ty = parsed
        key = (path.parent, base.lower(), path.suffix.lower())
        buckets.setdefault(key, []).append((base, tx, ty, path))

    tile_sets: dict[Path, TileSet] = {}
    logical: list[Path] = list(singles)
    for (parent, _, _), entries in buckets.items():
        coords = {(tx, ty) for _, tx, ty, _ in entries}
        if len(coords) < 2:
            logical.extend(p for _, _, _, p in entries)
            continue
        xs = sorted({tx for _, tx, _, _ in entries})
        ys = sorted({ty for _, _, ty, _ in entries})
        base_name = entries[0][0]
        missing = [(x, y) for y in range(max(ys) + 1) for x in range(max(xs) + 1) if (x, y) not in coords]
        if missing and strict:
            shown = ", ".join(f"[{x}, {y}]" for x, y in missing[:8])
            more = f" (+{len(missing) - 8} more)" if len(missing) > 8 else ""
            raise GaeaError(
                "missing_tiles",
                f"{base_name} has {len(coords)} of {(max(xs) + 1) * (max(ys) + 1)} tiles; "
                f"missing 0-based [x, y]: {shown}{more}",
                "rebuild the terrain, or pass tile=[x, y] to inspect one tile that exists",
            )
        suffix = entries[0][3].suffix
        mapped = {(tx, ty): p for _, tx, ty, p in sorted(entries, key=lambda e: (e[2], e[1]))}
        try:
            sub = parent.relative_to(build_root)
        except ValueError:
            sub = Path()
        tset = TileSet(
            base_stem=base_name,
            suffix=suffix,
            folder=build_root,
            tiles=mapped,
            raw_xs=tuple(xs),
            raw_ys=tuple(ys),
            cols=max(xs) + 1,
            rows=max(ys) + 1,
            subfolder=sub,
        )
        tile_sets[tset.virtual_path] = tset
        logical.append(tset.virtual_path)
    return sorted(logical, key=lambda p: str(p).lower()), tile_sets


def filter_files_by_tiles(
    files: Sequence[Path],
    tiles_x: Sequence[int] | None = None,
    tiles_y: Sequence[int] | None = None,
) -> list[Path]:
    """Filter tiled build files to matching 0-based ``tiles_x`` and/or ``tiles_y`` indices.

    Untiled files (manifests, single-image outputs) are kept unchanged. Raises ``unknown_tile`` if the
    requested indices match zero tiled files in a tiled build.
    """
    if tiles_x is None and tiles_y is None:
        return list(files)
    parsed_items: list[tuple[Path, tuple[str, int, int] | None]] = [
        (p, parse_tile_stem(p.stem)) for p in files
    ]
    tiled_only = [(p, info) for p, info in parsed_items if info is not None]
    if not tiled_only:
        raise GaeaError(
            "not_tiled",
            "This build has no tiled (_y<Y>_x<X>) outputs to filter with tiles_x / tiles_y",
            "omit tiles_x and tiles_y for single-image builds",
        )
    xs = sorted({info[1] for _, info in tiled_only if info is not None})
    ys = sorted({info[2] for _, info in tiled_only if info is not None})
    x_idx = {raw: i for i, raw in enumerate(xs)}
    y_idx = {raw: i for i, raw in enumerate(ys)}
    want_x = set(tiles_x) if tiles_x is not None else set(range(len(xs)))
    want_y = set(tiles_y) if tiles_y is not None else set(range(len(ys)))
    bad_x = sorted(want_x - set(range(len(xs))))
    bad_y = sorted(want_y - set(range(len(ys))))
    if bad_x or bad_y:
        raise GaeaError(
            "unknown_tile",
            f"Tile filter out of range (grid {len(xs)}x{len(ys)}: x 0..{len(xs) - 1}, y 0..{len(ys) - 1})",
            f"pass 0-based indices within x=0..{len(xs) - 1}, y=0..{len(ys) - 1}",
        )
    kept: list[Path] = []
    for path, info in parsed_items:
        if info is None:
            kept.append(path)
        elif x_idx[info[1]] in want_x and y_idx[info[2]] in want_y:
            kept.append(path)
    return kept


def load_mosaic(tset: TileSet, max_side: int = MOSAIC_MAX_SIDE) -> tuple[imaging.Loaded, tuple[int, int]]:
    """Stream and downsample a ``TileSet`` into a mosaic of at most ``max_side`` px on its longer side.

    Returns ``(loaded_mosaic, (full_width_px, full_height_px))``. Peak memory stays bounded to one tile
    plus the downsampled mosaic.
    """
    first_path = tset.first_tile
    # Probe single-tile dimensions with minimal work
    th, tw = imaging.image_dimensions(first_path)
    full_w, full_h = tw * tset.cols, th * tset.rows
    per_tile_max = max(32, math.ceil(max_side / max(tset.cols, tset.rows)))
    step = max(1, min(tw, th) // per_tile_max)

    first_loaded = imaging.load_image(first_path, step=step)
    cell_w = min(tw, per_tile_max)
    cell_h = min(th, per_tile_max)
    sample0 = fb.fit(first_loaded.data, (cell_w, cell_h))
    source = first_loaded.source
    del first_loaded

    # Grey until a tile with colour shows up: ``load_image`` returns a grey picture for a white or grey
    # tile (snow), so the first tile cannot decide for the whole mosaic.
    canvas = np.zeros((cell_h * tset.rows, cell_w * tset.cols), dtype=np.float32)
    has_color = False

    for (tx, ty), path in sorted(tset.tiles.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        if path == first_path:
            tile_small = sample0
        else:
            loaded = imaging.load_image(path, step=step)
            tile_small = fb.fit(loaded.data, (cell_w, cell_h))
            del loaded
        if tile_small.ndim == 3 and not has_color:
            canvas = np.repeat(canvas[:, :, None], 3, axis=2)
            has_color = True
        if has_color and tile_small.ndim == 2:
            tile_small = np.repeat(tile_small[:, :, None], 3, axis=2)
        elif not has_color and tile_small.ndim == 3:  # pragma: no cover - promoted above
            tile_small = tile_small.mean(axis=2)
        y0, y1 = ty * cell_h, (ty + 1) * cell_h
        x0, x1 = tx * cell_w, (tx + 1) * cell_w
        canvas[y0:y1, x0:x1] = tile_small

    channels = 3 if has_color else 1
    # Collapse grey stored as 3 identical channels across the whole mosaic
    if (
        canvas.ndim == 3
        and np.array_equal(canvas[:, :, 0], canvas[:, :, 1])
        and np.array_equal(canvas[:, :, 1], canvas[:, :, 2])
    ):
        canvas = canvas[:, :, 0]
        channels = 1
    return imaging.Loaded(np.ascontiguousarray(canvas, dtype=np.float32), source, channels), (full_w, full_h)
