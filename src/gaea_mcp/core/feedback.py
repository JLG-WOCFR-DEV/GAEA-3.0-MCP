"""Pictures that answer a question about a build: masks on the relief, before / after, contact sheet.

Author: Jérôme Le Gousse (JLG-WOCFR-DEV)

Every function returns a picture and the numbers behind it: a picture shows where something happens,
the numbers show how much, and neither is enough alone. Heights are compared in metres, at the scale
each build really has.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image as PILImage
from PIL import ImageDraw, ImageFont

from . import imaging, render3d
from .errors import GaeaError
from .scale import DEFAULT, TerrainScale

# Okabe-Ito colours: told apart with every common kind of colour blindness.
MASK_COLORS = ((0, 114, 178), (213, 94, 0), (0, 158, 115), (240, 228, 66), (204, 121, 167), (86, 180, 233))
MAX_MASKS = len(MASK_COLORS)
MASK_OPACITY = 0.7
WORKERS = 4  # threads that read and measure pictures (NumPy and Pillow work outside the GIL)
RAISED, LOWERED = np.array([0.80, 0.25, 0.10]), np.array([0.05, 0.35, 0.70])
INK, PAPER = (235, 238, 242), (32, 35, 40)
GAP = 6
CHANGED_SHARE = 0.001  # a height counts as changed from 0.1% of the relief on


@dataclass
class Layer:
    """One output, ready to draw."""

    name: str
    kind: str  # height | mask | color
    data: np.ndarray
    scale: TerrainScale = DEFAULT
    path: Path | None = None
    source: str = ""

    @property
    def gray(self) -> np.ndarray:
        return self.data.mean(axis=2) if self.data.ndim == 3 else self.data


def fit(data: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    """Float data at ``size`` = (width, height): averaged when it shrinks, interpolated when it grows."""
    if (data.shape[1], data.shape[0]) == size:
        return data
    smaller = data.shape[1] >= size[0] and data.shape[0] >= size[1]
    how = PILImage.Resampling.BOX if smaller else PILImage.Resampling.BILINEAR
    return render3d.resample(data, size, how)


def inside(data: np.ndarray, side: int) -> tuple[int, int]:
    """The (width, height) of a picture shrunk to ``side``; a smaller one keeps its size."""
    height, width = data.shape[:2]
    factor = min(1.0, side / max(height, width))
    return max(1, round(width * factor)), max(1, round(height * factor))


def _rgb(picture: np.ndarray) -> np.ndarray:
    return np.repeat(picture[:, :, None], 3, axis=2) if picture.ndim == 2 else picture


def _bytes(picture: np.ndarray) -> np.ndarray:
    return (np.clip(_rgb(picture), 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)


def relief(layer: Layer, size: tuple[int, int]) -> np.ndarray:
    """Hillshade 0..1 (H×W) of a height layer at its own scale."""
    small = fit(layer.gray, size)
    low, high = float(small.min()), float(small.max())
    level = (small - low) / (high - low) if high > low else np.zeros_like(small)
    return 0.75 * imaging.hillshade(small, scale=layer.scale) + 0.25 * level


# -- text ------------------------------------------------------------------------------------------


def _font(size: int) -> Any:
    return ImageFont.load_default(size)


def _shorten(text: str, font: Any, room: float) -> str:
    if font.getlength(text) <= room:
        return text
    while text and font.getlength(text + "…") > room:
        text = text[:-1]
    return text + "…"


def titled(picture: np.ndarray, title: str) -> np.ndarray:
    """The picture with a one-line title above it."""
    width = picture.shape[1]
    points = max(11, min(16, width // 32))
    font = _font(points)
    bar = PILImage.new("RGB", (width, points + 10), PAPER)
    ImageDraw.Draw(bar).text((6, 4), _shorten(title, font, width - 12), fill=INK, font=font)
    return np.vstack([np.asarray(bar), picture])


def legend(width: int, entries: list[tuple[tuple[int, int, int], str]]) -> np.ndarray:
    """Colour swatches with their text, on as many lines as they need."""
    points = max(11, min(16, width // 36))
    font, line = _font(points), points + 9
    places: list[tuple[int, int, tuple[int, int, int], str]] = []
    x, y = 6, 0
    for color, text in entries:
        text = _shorten(text, font, width - 3 * points)
        need = int(font.getlength(text)) + 2 * points + 6
        if x > 6 and x + need > width:
            x, y = 6, y + line
        places.append((x, y, color, text))
        x += need
    bar = PILImage.new("RGB", (width, y + line + 4), PAPER)
    draw = ImageDraw.Draw(bar)
    for left, top, color, text in places:
        draw.rectangle((left, top + 5, left + points - 1, top + 4 + points), fill=color)
        draw.text((left + points + 5, top + 3), text, fill=INK, font=font)
    return np.asarray(bar)


def grid(tiles: list[np.ndarray], columns: int) -> np.ndarray:
    """Tiles in rows of ``columns``; a smaller tile is centred in its cell."""
    height, width = max(t.shape[0] for t in tiles), max(t.shape[1] for t in tiles)
    rows = -(-len(tiles) // columns)
    out = np.empty((rows * (height + GAP) - GAP, columns * (width + GAP) - GAP, 3), dtype=np.uint8)
    out[:] = PAPER
    for index, tile in enumerate(tiles):
        top = (index // columns) * (height + GAP)
        left = (index % columns) * (width + GAP) + (width - tile.shape[1]) // 2
        out[top : top + tile.shape[0], left : left + tile.shape[1]] = tile
    return out


# -- overlay ---------------------------------------------------------------------------------------


def _gain(mask: np.ndarray) -> float:
    """How much a faint mask is brightened to be visible in an overlay (never its numbers)."""
    top = float(np.percentile(mask, 99.5))
    return 1.0 if top >= 0.5 or top <= 1e-4 else min(0.9 / top, 50.0)


def paint(base: np.ndarray, masks: list[Layer]) -> tuple[np.ndarray, list[dict[str, Any]]]:
    """``base`` (0..1, grey or colour) with each mask in its own colour; returns picture and numbers."""
    if not masks:
        raise GaeaError(
            "no_masks", "This build has no mask outputs", "pass masks=[output names], or mark one"
        )
    if len(masks) > MAX_MASKS:
        raise GaeaError("too_many_masks", f"{len(masks)} masks", f"pass at most {MAX_MASKS} with masks=[…]")
    size = (base.shape[1], base.shape[0])
    out = _rgb(base).astype(np.float32)
    rows = []

    def measure(layer: Layer) -> tuple[float, np.ndarray, dict[str, Any]]:
        mask = layer.gray
        return _gain(mask), fit(mask, size), imaging.mask_stats(mask)

    with ThreadPoolExecutor(WORKERS) as pool:
        measured = list(pool.map(measure, masks))
    for color, layer, (gain, small, numbers) in zip(MASK_COLORS, masks, measured, strict=False):
        cover = np.clip(small * gain, 0.0, 1.0)[:, :, None] * MASK_OPACITY
        out = out * (1 - cover) + np.array(color, dtype=np.float32) / 255.0 * cover
        rows.append({"name": layer.name, "color": color, "gain": round(gain, 1), **numbers})
    return out, rows


def overlaps(masks: list[Layer], least_pct: float = 0.1) -> list[tuple[str, str, float]]:
    """Pairs of masks that both reach 0.5 on the same pixels: (name, name, % of the terrain)."""
    if len(masks) < 2:
        return []
    size = inside(masks[0].data, 1024)
    on = [fit(m.gray, size) >= 0.5 for m in masks]
    found = []
    for i, first in enumerate(masks):
        for j in range(i + 1, len(masks)):
            share = 100.0 * float(np.count_nonzero(on[i] & on[j])) / on[i].size
            if share >= least_pct:
                found.append((first.name, masks[j].name, round(share, 2)))
    return sorted(found, key=lambda row: -row[2])


def mask_legend(width: int, rows: list[dict[str, Any]]) -> np.ndarray:
    return legend(
        width,
        [
            (
                r["color"],
                f"{r['name']} {r['cover_50_pct']:g}%" + (f" (x{r['gain']:g})" if r["gain"] > 1 else ""),
            )
            for r in rows
        ],
    )


def overlay(base: Layer, masks: list[Layer], size: int) -> tuple[np.ndarray, list[dict[str, Any]]]:
    at = inside(base.data, size)
    under = fit(base.data, at) if base.kind == "color" else relief(base, at)
    picture, rows = paint(under, masks)
    return np.vstack([_bytes(picture), mask_legend(at[0], rows)]), rows


# -- compare ---------------------------------------------------------------------------------------


def _diverging(delta: np.ndarray, top: float, shade: np.ndarray) -> np.ndarray:
    """Grey relief where nothing changed, red where ``delta`` is above 0, blue below."""
    amount = (
        np.clip(np.abs(delta) / top, 0.0, 1.0)[:, :, None] ** 0.7 if top > 0 else np.zeros((*delta.shape, 1))
    )
    tint = np.where(delta[:, :, None] > 0, RAISED, LOWERED)
    return _rgb(0.35 + 0.6 * shade) * (1 - amount) + tint * (0.45 + 0.55 * shade[:, :, None]) * amount


def compare_heights(a: Layer, b: Layer, side: int) -> tuple[list[np.ndarray], dict[str, Any]]:
    """Panels and numbers of B - A in metres (volumes only when both cover the same width)."""
    size = (min(a.data.shape[1], b.data.shape[1]), min(a.data.shape[0], b.data.shape[0]))
    first, second = fit(a.gray, size), fit(b.gray, size)
    base_a, base_b = a.scale.base_m, b.scale.base_m
    both = base_a is not None and base_b is not None
    shift = float(base_b) - float(base_a) if base_a is not None and base_b is not None else 0.0
    delta = second.astype(np.float64) * b.scale.relief_m - first.astype(np.float64) * a.scale.relief_m + shift
    limit = CHANGED_SHARE * max(a.scale.relief_m, b.scale.relief_m)
    same_width = abs(a.scale.width_m - b.scale.width_m) <= 1e-3 * a.scale.width_m
    numbers: dict[str, Any] = {
        "kind": "height",
        "identical": bool(np.array_equal(first, second) and a.scale == b.scale),
        "compared_px": list(size),
        "resampled": a.data.shape[:2] != b.data.shape[:2],
        "mean_m": round(float(delta.mean()), 3),
        "rms_m": round(float(np.sqrt((delta * delta).mean())), 3),
        "p50_abs_m": round(float(np.percentile(np.abs(delta), 50)), 3),
        "p95_abs_m": round(float(np.percentile(np.abs(delta), 95)), 3),
        "max_raised_m": round(max(0.0, float(delta.max())), 3),
        "max_lowered_m": round(max(0.0, -float(delta.min())), 3),
        "changed_pct": round(100.0 * float(np.count_nonzero(np.abs(delta) > limit)) / delta.size, 2),
        "changed_from_m": round(limit, 3),
        "altitudes": both,
        "same_scale": same_width and abs(a.scale.relief_m - b.scale.relief_m) <= 1e-3 * a.scale.relief_m,
    }
    if same_width:
        area = (a.scale.width_m / size[0]) ** 2
        numbers["raised_m3"] = round(float(delta[delta > 0].sum()) * area)
        numbers["lowered_m3"] = round(-float(delta[delta < 0].sum()) * area)
    at = inside(first, side)
    top = float(np.percentile(np.abs(delta), 99.5)) or float(np.abs(delta).max())
    small = fit(delta.astype(np.float32), at)
    numbers["color_top_m"] = round(top, 3)
    panels = [_bytes(relief(a, at)), _bytes(relief(b, at)), _bytes(_diverging(small, top, relief(a, at)))]
    return panels, numbers


def compare_masks(a: Layer, b: Layer, side: int) -> tuple[list[np.ndarray], dict[str, Any]]:
    size = (min(a.data.shape[1], b.data.shape[1]), min(a.data.shape[0], b.data.shape[0]))
    first, second = fit(a.gray, size), fit(b.gray, size)
    on_a, on_b = first >= 0.5, second >= 0.5
    either = int(np.count_nonzero(on_a | on_b))
    delta = second - first
    numbers: dict[str, Any] = {
        "kind": "mask",
        "identical": bool(np.array_equal(first, second)),
        "compared_px": list(size),
        "resampled": a.data.shape[:2] != b.data.shape[:2],
        "cover_50_pct": [imaging.mask_stats(m.gray)["cover_50_pct"] for m in (a, b)],
        "gained_pct": round(100.0 * float(np.count_nonzero(on_b & ~on_a)) / on_a.size, 2),
        "lost_pct": round(100.0 * float(np.count_nonzero(on_a & ~on_b)) / on_a.size, 2),
        "overlap_iou": round(float(np.count_nonzero(on_a & on_b)) / either, 3) if either else None,
        "mean_abs": round(float(np.abs(delta).mean()), 4),
    }
    at = inside(first, side)
    flat = np.full((at[1], at[0]), 0.4, dtype=np.float32)
    panels = [_bytes(fit(first, at)), _bytes(fit(second, at)), _bytes(_diverging(fit(delta, at), 1.0, flat))]
    return panels, numbers


def compare_colors(a: Layer, b: Layer, side: int) -> tuple[list[np.ndarray], dict[str, Any]]:
    size = (min(a.data.shape[1], b.data.shape[1]), min(a.data.shape[0], b.data.shape[0]))
    first, second = fit(_rgb(a.data), size), fit(_rgb(b.data), size)
    delta = np.abs(second - first)
    worst = delta.max(axis=2)
    numbers: dict[str, Any] = {
        "kind": "color",
        "identical": bool(np.array_equal(first, second)),
        "compared_px": list(size),
        "resampled": a.data.shape[:2] != b.data.shape[:2],
        "mean_diff_255": round(float(delta.mean()) * 255.0, 2),
        "max_diff_255": round(float(delta.max()) * 255.0),
        "changed_pct": round(100.0 * float(np.count_nonzero(worst > 2.5 / 255.0)) / worst.size, 2),
    }
    at = inside(first, side)
    top = float(worst.max()) or 1.0
    return [_bytes(fit(first, at)), _bytes(fit(second, at)), _bytes(fit(worst, at) / top)], numbers


def compare(a: Layer, b: Layer, size: int) -> tuple[np.ndarray, dict[str, Any]]:
    """A | B | difference, with titles and a legend; and the numbers of the difference."""
    if a.kind != b.kind:
        raise GaeaError(
            "different_kinds", f"{a.name} is a {a.kind}, {b.name} a {b.kind}", "compare the same output"
        )
    shape_a, shape_b = a.data.shape[0] / a.data.shape[1], b.data.shape[0] / b.data.shape[1]
    if abs(shape_a - shape_b) > 0.01:
        raise GaeaError(
            "different_shapes", "The two pictures have different proportions", "compare like with like"
        )
    side = max(64, (size - 2 * GAP) // 3)
    work = {"height": compare_heights, "mask": compare_masks, "color": compare_colors}[a.kind]
    panels, numbers = work(a, b, side)
    swatch = tuple(round(v * 255) for v in RAISED), tuple(round(v * 255) for v in LOWERED)
    if a.kind == "height":
        top = numbers["color_top_m"]
        entries = [(swatch[0], f"higher in B (full: {top:g} m)"), (swatch[1], "lower in B")]
    elif a.kind == "mask":
        entries = [(swatch[0], "gained in B"), (swatch[1], "lost in B")]
    else:
        entries = [((255, 255, 255), f"difference (white: {numbers['max_diff_255']} of 255)")]
    titles = (f"A: {a.source or a.name}", f"B: {b.source or b.name}", "B - A")
    picture = grid([titled(p, t) for p, t in zip(panels, titles, strict=True)], 3)
    return np.vstack([picture, legend(picture.shape[1], entries)]), numbers  # type: ignore[arg-type]


# -- contact sheets --------------------------------------------------------------------------------


def slope_picture(layer: Layer, size: tuple[int, int]) -> np.ndarray:
    """Slopes in colour: green up to 20°, yellow, orange, red from 60° on (measured, then shrunk)."""
    slope = fit(imaging.slope_deg(layer.gray, layer.scale), size)
    stops = np.array([0.0, 20.0, 35.0, 50.0, 65.0])
    colors = np.array(
        [[0.20, 0.35, 0.25], [0.45, 0.62, 0.35], [0.94, 0.85, 0.35], [0.88, 0.47, 0.15], [0.65, 0.10, 0.12]]
    )
    return np.stack([np.interp(slope, stops, colors[:, i]) for i in range(3)], axis=2)


def sheet(
    height: Layer,
    color: Layer | None,
    masks: list[Layer],
    size: int,
    camera: render3d.Camera,
    sun: render3d.Sun,
) -> tuple[np.ndarray, list[dict[str, Any]], dict[str, Any]]:
    """Four views of one build: 3D, hillshade, colour (or slopes), masks (or slopes)."""
    side = max(64, (size - GAP) // 2)
    at = inside(height.data, side)
    drape = color.data if color else None
    solid, info = render3d.render(height.data, height.scale, drape, camera, sun, (side, at[1]))
    tiles = [titled(solid, "3D, true proportions"), titled(_bytes(relief(height, at)), "hillshade, north up")]
    slopes = titled(
        _bytes(slope_picture(height, at)), "slope: green < 20°, yellow 35°, orange 50°, red > 60°"
    )
    rows: list[dict[str, Any]] = []
    if color:
        tiles.append(titled(_bytes(fit(color.data, at)), f"colour: {color.name}"))
    if masks:
        painted, rows = paint(relief(height, at), masks)
        tiles.append(titled(_bytes(painted), "masks"))
    if len(tiles) < 4:
        tiles.insert(2, slopes)
    picture = grid(tiles, 2)
    if rows:
        picture = np.vstack([picture, mask_legend(picture.shape[1], rows)])
    return picture, rows, info


def contact(
    layers: list[Layer], size: int, solid: bool, camera: render3d.Camera, sun: render3d.Sun
) -> np.ndarray:
    """The same output of several builds side by side (a sweep, variations)."""
    columns = {2: 2, 4: 2, 3: 3, 5: 3, 6: 3}.get(len(layers), 4)
    side = max(64, (size - (columns - 1) * GAP) // columns)
    tiles = []
    for layer in layers:
        at = inside(layer.data, side)
        if layer.kind == "height" and solid:
            wide = (side, max(48, round(side * 0.7)))
            picture = render3d.render(layer.data, layer.scale, None, camera, sun, wide)[0]
        elif layer.kind == "height":
            picture = _bytes(relief(layer, at))
        else:
            picture = _bytes(fit(layer.data, at))
        tiles.append(titled(picture, layer.source or layer.name))
    return grid(tiles, columns)
