"""A perspective picture of a height map: NumPy only, no window, no GPU, same input = same picture.

Author: Jérôme Le Gousse (JLG-WOCFR-DEV)

A height map has one height per point, so each vertical screen column can be solved alone. Along the
ground track of a column, the terrain seen at distance ``t`` rises to ``(h - eye) / t`` on a vertical
screen; the running maximum of that value is the visible silhouette, and a binary search in it gives
the first hit of every pixel. The picture for a tilted camera is that vertical screen seen through the
tilt (a homography), which is exact as long as the view stays below straight down.

Axes: the top of the picture is north (y grows north, x grows east), heights are metres above height 0.
Azimuths are compass bearings (0 = north, 90 = east), of the place the camera or the sun stands at.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np
from PIL import Image as PILImage

from .errors import GaeaError
from .scale import DEFAULT, TerrainScale

MAX_GRID = 2048  # cells per side that are rendered; larger maps are averaged down first
SHADOW_GRID = 1024
MAX_SCREEN = 1800  # columns / rows of the vertical screen
FOV_DEG = 36.0  # vertical field of view of the whole-terrain view
EYE_FOV_DEG = 60.0  # and of a camera standing in the terrain
MIN_ELEVATION, MAX_ELEVATION = 5.0, 55.0
SKY_LOW, SKY_HIGH = np.array([0.80, 0.85, 0.90]), np.array([0.42, 0.58, 0.78])
GROUND = np.array([0.23, 0.25, 0.28])  # below the tile
CUT = np.array([0.30, 0.26, 0.23])  # the sides of the tile
SUN_COLOR, SKY_COLOR = np.array([1.0, 0.95, 0.86]), np.array([0.62, 0.72, 0.88])


@dataclass(frozen=True)
class Camera:
    """Whole-terrain view by default; ``eye`` puts the camera into the terrain instead."""

    azimuth: float = 200.0
    elevation: float = 30.0
    zoom: float = 1.0
    target: tuple[float, float] = (0.5, 0.5)  # fractions of the picture, from its top-left corner
    eye: tuple[float, float] | None = None
    eye_height_m: float = 30.0


@dataclass(frozen=True)
class Sun:
    azimuth: float = 315.0
    altitude: float = 40.0


def _shrink(data: np.ndarray, side: int) -> np.ndarray:
    """Average a picture down so that its longer side is at most ``side``."""
    height, width = data.shape[:2]
    if max(height, width) <= side:
        return data.astype(np.float32)
    factor = side / max(height, width)
    size = (max(2, round(width * factor)), max(2, round(height * factor)))
    return resample(data, size, PILImage.Resampling.BOX)


def resample(data: np.ndarray, size: tuple[int, int], how: PILImage.Resampling) -> np.ndarray:
    """Resize float data (H×W or H×W×3) to ``size`` = (width, height) without going through 8 bits."""
    layers = [data] if data.ndim == 2 else [data[:, :, i] for i in range(data.shape[2])]
    out = [
        np.asarray(PILImage.fromarray(np.ascontiguousarray(a, dtype=np.float32)).resize(size, how))
        for a in layers
    ]
    return out[0] if data.ndim == 2 else np.stack(out, axis=2)


def _sample(data: np.ndarray, col: np.ndarray, row: np.ndarray) -> np.ndarray:
    """Bilinear samples at float pixel positions, clamped to the picture."""
    height, width = data.shape[:2]
    col, row = np.clip(col, 0, width - 1), np.clip(row, 0, height - 1)
    c0 = np.minimum(col.astype(np.int32), width - 2)
    r0 = np.minimum(row.astype(np.int32), height - 2)
    fc, fr = (col - c0).astype(np.float32), (row - r0).astype(np.float32)
    flat = data.reshape(height * width, -1) if data.ndim == 3 else data.reshape(-1)
    at = r0.astype(np.int64) * width + c0
    if data.ndim == 3:
        fc, fr = fc[..., None], fr[..., None]
    top = flat[at] * (1 - fc) + flat[at + 1] * fc
    low = flat[at + width] * (1 - fc) + flat[at + width + 1] * fc
    return top * (1 - fr) + low * fr


def sun_vector(sun: Sun) -> np.ndarray:
    """Unit vector (east, north, up) towards the sun."""
    azimuth, altitude = math.radians(sun.azimuth), math.radians(sun.altitude)
    flat = math.cos(altitude)
    return np.array([math.sin(azimuth) * flat, math.cos(azimuth) * flat, math.sin(altitude)])


def cast_shadow(ground: np.ndarray, cell: float, sun: Sun) -> np.ndarray:
    """1 where the sun reaches the ground, 0 in the shadow of other terrain, soft over about a cell."""
    height, width = ground.shape
    toward = sun_vector(sun)
    rise = math.tan(math.radians(sun.altitude)) * cell  # metres gained per cell walked
    longest = max(abs(toward[0]), abs(toward[1]))
    if longest < 1e-6:
        return np.ones_like(ground)
    dx, dy = toward[0] / longest, -toward[1] / longest  # columns, rows per step
    length = math.hypot(dx, dy)
    steps = int(min(max(height, width), float(np.ptp(ground)) / max(rise * length, 1e-9))) + 1
    over = np.full_like(ground, -np.inf)
    for k in range(1, steps + 1):
        c, r = round(dx * k), round(dy * k)
        if abs(c) >= width or abs(r) >= height:
            break
        here = (slice(max(0, -r), height - max(0, r)), slice(max(0, -c), width - max(0, c)))
        there = (slice(max(0, r), height - max(0, -r)), slice(max(0, c), width - max(0, -c)))
        np.maximum(over[here], ground[there] - np.float32(k * length * rise), out=over[here])
    return 1.0 - np.clip((over - ground) / max(rise, 1e-6), 0.0, 1.0)


def light(ground: np.ndarray, cell: float, sun: Sun) -> np.ndarray:
    """Light arriving at every cell (H×W×3): sun with cast shadows, plus sky light dimmed in hollows."""
    dy, dx = np.gradient(ground, cell)
    normal_z = 1.0 / np.sqrt(dx * dx + dy * dy + 1.0)
    toward = sun_vector(sun)
    facing = np.clip((-dx * toward[0] + dy * toward[1] + toward[2]) * normal_z, 0.0, 1.0)
    height, width = ground.shape
    small = _shrink(ground, SHADOW_GRID)
    shadow = cast_shadow(small, cell * width / small.shape[1], sun)
    if small.shape != ground.shape:
        shadow = resample(shadow, (width, height), PILImage.Resampling.BILINEAR)
    coarse = _shrink(ground, 64)  # how far a cell lies below its surroundings
    around = resample(coarse, (width, height), PILImage.Resampling.BICUBIC)
    reach = cell * width / 24.0
    open_sky = np.clip(0.85 + 0.6 * (ground - around) / reach, 0.35, 1.0) * (0.55 + 0.45 * normal_z)
    direct = (facing * shadow)[:, :, None] * SUN_COLOR * 1.15
    return (direct + open_sky[:, :, None] * SKY_COLOR * 0.42).astype(np.float32)


def clay(ground: np.ndarray, cell: float) -> np.ndarray:
    """A neutral colour when no colour map is draped: soft ground, paler steep rock."""
    dy, dx = np.gradient(ground, cell)
    steep = np.clip((np.degrees(np.arctan(np.hypot(dx, dy))) - 25.0) / 25.0, 0.0, 1.0)[:, :, None]
    return (np.array([0.55, 0.54, 0.47]) * (1 - steep) + np.array([0.80, 0.76, 0.69]) * steep).astype(
        np.float32
    )


@dataclass(frozen=True)
class _View:
    eye: np.ndarray  # metres (east, north, up)
    forward: np.ndarray  # unit, horizontal
    pitch: float  # radians, negative looks down
    focal: float  # in heights of the picture


def _bearing(vector: np.ndarray) -> float:
    return math.degrees(math.atan2(vector[0], vector[1])) % 360.0


def _place(camera: Camera, ground: np.ndarray, width_m: float, depth_m: float, aspect: float) -> _View:
    rows, cols = ground.shape

    def surface(x: float, y: float) -> float:
        col, row = x / width_m * (cols - 1), (1 - y / depth_m) * (rows - 1)
        return float(_sample(ground, np.array([col]), np.array([row]))[0])

    tx, ty = camera.target[0] * width_m, (1 - camera.target[1]) * depth_m
    cell = width_m / cols
    if camera.eye is not None:
        ex, ey = camera.eye[0] * width_m, (1 - camera.eye[1]) * depth_m
        flat = np.array([tx - ex, ty - ey])
        far = float(np.hypot(*flat))
        if far < 2 * cell:
            raise GaeaError("bad_camera", "eye and target are the same place", "move target away from eye")
        eye_z = surface(ex, ey) + max(camera.eye_height_m, 0.5)
        pitch = math.atan2(surface(tx, ty) - eye_z, far)
        limit = math.radians(MAX_ELEVATION)
        forward = np.array([*(flat / far), 0.0])
        focal = 0.5 / math.tan(math.radians(EYE_FOV_DEG) / 2) * camera.zoom
        return _View(np.array([ex, ey, eye_z]), forward, min(max(pitch, -limit), limit), focal)
    azimuth, pitch = math.radians(camera.azimuth), -math.radians(camera.elevation)
    back = np.array([math.sin(azimuth), math.cos(azimuth)])
    forward = np.array([-back[0], -back[1], 0.0])
    aim = np.array([tx, ty, surface(tx, ty) if camera.zoom > 1.5 else float(ground.mean())])
    focal = 0.5 / math.tan(math.radians(FOV_DEG) / 2)
    ahead = forward * math.cos(pitch) + np.array([0, 0, math.sin(pitch)])
    up = -forward * math.sin(pitch) + np.array([0, 0, math.cos(pitch)])
    right = np.array([forward[1], -forward[0], 0.0])
    tops = (float(ground.min()), float(ground.max()))
    # The nearest camera from which every corner of the terrain's box is inside the picture.
    middle = np.array([width_m / 2, depth_m / 2, sum(tops) / 2])
    box = np.array([[x, y, z] for x in (0.0, width_m) for y in (0.0, depth_m) for z in tops])
    away = 0.0
    for _ in range(6):  # fit, then slide the box to the middle of the picture, and again
        corners = box - middle
        across, above, deep = corners @ right, corners @ up, corners @ ahead
        side = np.maximum(np.abs(across) / aspect, np.abs(above)) * focal / 0.47
        away = float((side - deep).max())
        seen_x, seen_y = across / (away + deep), above / (away + deep)
        middle = middle + right * away * float(seen_x.min() + seen_x.max()) / 2
        middle = middle + up * away * float(seen_y.min() + seen_y.max()) / 2
    if camera.zoom <= 1.0 and camera.target == (0.5, 0.5):
        aim = middle
    eye = aim - ahead * away / camera.zoom
    if 0 <= eye[0] <= width_m and 0 <= eye[1] <= depth_m:  # a close view must not start underground
        eye[2] = max(eye[2], surface(eye[0], eye[1]) + 2 * cell)
    return _View(eye, forward, pitch, focal)


def _silhouettes(
    ground: np.ndarray, view: _View, width_m: float, depth_m: float, us: np.ndarray, vs: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """First hit of every (v, u) of the vertical screen: distance, "is a cut side", "hits something"."""
    rows, cols = ground.shape
    cell = width_m / cols
    right = np.array([view.forward[1], -view.forward[0]])
    corners = np.array([[0, 0], [width_m, 0], [0, depth_m], [width_m, depth_m]]) - view.eye[:2]
    along = corners @ view.forward[:2]
    start, end = max(float(along.min()), 0.5 * cell), float(along.max())
    if end <= start:
        raise GaeaError("bad_camera", "the camera looks away from the terrain", "turn azimuth or target")
    # Steps of 0.7 cell; a tilted column covers more ground per step, so wide views take finer ones.
    step = 0.7 * cell / math.sqrt(1 + float(np.abs(us).max()) ** 2)
    ts = np.arange(start, end + step, step, dtype=np.float32)
    dist = np.zeros((len(vs), len(us)), dtype=np.float32)
    side = np.zeros(dist.shape, dtype=bool)
    solid = np.zeros(dist.shape, dtype=bool)
    floor = float(ground.min()) - 0.01 * width_m  # the tile is shown as a block this deep
    inside_eye = 0 <= view.eye[0] <= width_m and 0 <= view.eye[1] <= depth_m
    for first in range(0, len(us), 256):  # in slices: a full table would take a lot of memory
        u = us[first : first + 256]
        dirs = view.forward[:2][:, None] + right[:, None] * u[None, :]
        x = view.eye[0] + ts[:, None] * dirs[0][None, :]
        y = view.eye[1] + ts[:, None] * dirs[1][None, :]
        inside = (x >= 0) & (x <= width_m) & (y >= 0) & (y <= depth_m)
        height = _sample(ground, x / width_m * (cols - 1), (1 - y / depth_m) * (rows - 1))
        rise = np.where(inside, (height - view.eye[2]) / ts[:, None], -np.inf)
        crest = np.maximum.accumulate(rise, axis=0)
        enter = np.argmax(inside, axis=0)
        for j in range(len(u)):
            if not inside[enter[j], j]:
                continue
            hit = np.searchsorted(crest[:, j], vs, side="left")
            seen = hit < len(ts)
            hit = np.minimum(hit, len(ts) - 1)
            at_edge = seen & (hit == enter[j])
            now, before = rise[hit, j], rise[np.maximum(hit - 1, 0), j]
            with np.errstate(invalid="ignore", divide="ignore"):
                part = np.where(at_edge | ~np.isfinite(before), 1.0, (vs - before) / (now - before))
            t = ts[hit] - step * (1 - np.clip(part, 0.0, 1.0))
            if not inside_eye:
                bottom = (floor - view.eye[2]) / ts[enter[j]]
                seen &= ~at_edge | (vs >= bottom)
                side[:, first + j] = at_edge
            dist[:, first + j], solid[:, first + j] = t, seen
    return dist, side, solid


def render(
    height: np.ndarray,
    scale: TerrainScale = DEFAULT,
    color: np.ndarray | None = None,
    camera: Camera = Camera(),  # noqa: B008 - frozen
    sun: Sun = Sun(),  # noqa: B008 - frozen
    size: tuple[int, int] = (768, 480),
    exaggeration: float = 1.0,
) -> tuple[np.ndarray, dict[str, Any]]:
    """An 8-bit RGB picture (H×W×3) of ``height`` (0..1) with ``color`` (sRGB 0..1) draped over it."""
    if not MIN_ELEVATION <= camera.elevation <= MAX_ELEVATION:
        raise GaeaError(
            "bad_camera",
            f"elevation {camera.elevation:g}",
            f"use {MIN_ELEVATION:g}..{MAX_ELEVATION:g} degrees (image shows the terrain from above)",
        )
    if height.ndim == 3:
        height = height.mean(axis=2)
    out_w, out_h = size
    close = camera.eye is not None or camera.zoom > 1.5
    grid = MAX_GRID if close else min(MAX_GRID, round(1.5 * max(size)))
    ground = _shrink(height, grid) * np.float32(scale.relief_m * exaggeration)
    rows, cols = ground.shape
    width_m, cell = scale.width_m, scale.width_m / cols
    depth_m = cell * rows
    view = _place(camera, ground, width_m, depth_m, out_w / out_h)

    # Every output pixel (twice as fine, averaged at the end) as a position on the vertical screen.
    wide, high = out_w * 2, out_h * 2
    px = ((np.arange(wide) + 0.5) / wide - 0.5) * (out_w / out_h) / view.focal
    py = (0.5 - (np.arange(high) + 0.5) / high) / view.focal
    ahead = math.cos(view.pitch) - py * math.sin(view.pitch)
    if ahead.min() <= 0.05:
        raise GaeaError("bad_camera", "the view reaches straight down", "use a lower elevation or more zoom")
    v_out = (math.sin(view.pitch) + py * math.cos(view.pitch)) / ahead
    u_edge = float(np.abs(px).max() / ahead.min())
    n_u = int(min(MAX_SCREEN, math.ceil(2 * u_edge / float((px[1] - px[0]) / ahead.max()))))
    n_v = int(min(MAX_SCREEN, math.ceil(float(np.ptp(v_out)) / float(np.abs(np.diff(v_out)).min()))))
    us = np.linspace(-u_edge, u_edge, max(n_u, 2), dtype=np.float32)
    vs = np.linspace(float(v_out.min()), float(v_out.max()), max(n_v, 2), dtype=np.float32)

    dist, side, solid = _silhouettes(ground, view, width_m, depth_m, us, vs)
    right = np.array([view.forward[1], -view.forward[0]])
    ground_hit = solid & ~side
    reach, across = dist[ground_hit], np.broadcast_to(us, dist.shape)[ground_hit]
    x = view.eye[0] + reach * (view.forward[0] + right[0] * across)
    y = view.eye[1] + reach * (view.forward[1] + right[1] * across)
    col = (x / width_m * (cols - 1)).astype(np.float32)
    row = ((1 - y / depth_m) * (rows - 1)).astype(np.float32)

    if color is None:
        albedo = clay(ground, cell)
    else:
        albedo = _shrink(color if color.ndim == 3 else np.repeat(color[:, :, None], 3, axis=2), grid)
        if albedo.shape[:2] != ground.shape:
            albedo = resample(albedo, (cols, rows), PILImage.Resampling.BILINEAR)
        albedo = np.clip(albedo, 0.0, 1.0) ** 2.2
    lit = np.empty((*dist.shape, 3), dtype=np.float32)
    lit[:] = CUT * 0.55  # the sides of the tile; the ground goes over it
    lit[ground_hit] = _sample((albedo * light(ground, cell, sun)).astype(np.float32), col, row)
    behind = np.maximum(dist - float(dist[solid].min()) if solid.any() else dist, 0.0)
    haze = np.clip(1 - np.exp(-behind / (12.0 * max(width_m, depth_m))), 0.0, 0.5)[..., None]
    haze = haze.astype(np.float32)
    lit = lit * (1 - haze) + (SKY_LOW**2.2).astype(np.float32) * haze
    up = np.clip(vs[:, None, None] / 0.6, 0.0, 1.0)
    back = np.where(vs[:, None, None] >= 0, SKY_LOW * (1 - up) + SKY_HIGH * up, GROUND) ** 2.2
    screen = np.where(solid[..., None], lit, back).astype(np.float32)

    u_at = ((px[None, :] / ahead[:, None] + u_edge) / (2 * u_edge) * (len(us) - 1)).astype(np.float32)
    v_at = ((v_out - vs[0]) / (vs[-1] - vs[0]) * (len(vs) - 1)).astype(np.float32)
    fine = _sample(screen, u_at, np.repeat(v_at[:, None], wide, axis=1))
    small = fine.reshape(out_h, 2, out_w, 2, 3).mean(axis=(1, 3))
    picture = (np.clip(small, 0.0, 1.0) ** (1 / 2.2) * 255.0 + 0.5).astype(np.uint8)
    shown = solid[np.rint(v_at).astype(np.int32)[:, None], np.rint(u_at).astype(np.int32)]
    info = {
        "eye_m": [round(float(v), 1) for v in view.eye],
        "looking_deg": round(_bearing(view.forward), 1) % 360.0,
        "pitch_deg": round(math.degrees(view.pitch), 1),
        "grid": [cols, rows],
        "terrain_pct": round(100.0 * float(np.count_nonzero(shown)) / shown.size, 1),
    }
    return picture, info
