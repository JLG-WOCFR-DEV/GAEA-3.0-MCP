"""Coarse Horizon Skirt generation and seam blending for Houdini and Blender scenes.

Builds a 3x wider outer heightfield (either procedurally extrapolated from the hero terrain's
edges or resampled from an external heightmap file) whose boundary matches the hero terrain
within a few metres, with its interior depressed slightly below the hero footprint so it never
z-fights with the hero mesh.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image as PILImage

from . import images, imaging
from .errors import GaeaError


def _resample_f32(arr: np.ndarray, size: int) -> np.ndarray:
    data = np.ascontiguousarray(arr if arr.ndim == 2 else arr[..., 0], dtype=np.float32)
    if data.shape == (size, size):
        return data
    return np.asarray(PILImage.fromarray(data, mode="F").resize((size, size), PILImage.Resampling.BICUBIC))


def _load_external_horizon(source: str) -> tuple[np.ndarray, bool]:
    """Load an external horizon heightmap, returning ``(float32_array, is_metres)``.

    Values outside ``[-0.001, 1.001]`` are preserved in raw metres instead of being clipped to ``0..1``.
    """
    p = Path(source.strip().strip('"'))
    if not p.exists():
        raise GaeaError("horizon_not_found", f"Horizon source not found: {p}", "pass 'auto' or a valid path")
    if p.is_dir():
        candidates = [
            f
            for f in sorted(p.iterdir())
            if f.is_file() and f.suffix.lower() in imaging.IMAGE_SUFFIXES and "height" in f.stem.lower()
        ]
        if not candidates:
            candidates = [
                f for f in sorted(p.iterdir()) if f.is_file() and f.suffix.lower() in imaging.IMAGE_SUFFIXES
            ]
        if not candidates:
            raise GaeaError("horizon_not_found", f"No height image in {p}", "pass an image file or 'auto'")
        p = candidates[0]
    loaded = imaging.load_image(p)
    arr = (loaded.data if loaded.data.ndim == 2 else loaded.data.mean(axis=2)).astype(np.float32)
    arr_min, arr_max = float(np.nanmin(arr)), float(np.nanmax(arr))
    is_metres = arr_max > 1.001 or arr_min < -0.001
    if is_metres:
        return np.nan_to_num(arr, nan=arr_min), True
    return np.clip(np.nan_to_num(arr, nan=0.0), 0.0, 1.0), False


def _sample_hero_bilinear(hero: np.ndarray, u: np.ndarray, v: np.ndarray) -> np.ndarray:
    h, w = hero.shape
    fx = np.clip(u, 0.0, 1.0) * (w - 1)
    fy = np.clip(v, 0.0, 1.0) * (h - 1)
    x0 = np.floor(fx).astype(np.int32)
    y0 = np.floor(fy).astype(np.int32)
    x1 = np.minimum(x0 + 1, w - 1)
    y1 = np.minimum(y0 + 1, h - 1)
    tx = (fx - x0).astype(np.float32)
    ty = (fy - y0).astype(np.float32)
    top = hero[y0, x0] * (1.0 - tx) + hero[y0, x1] * tx
    bot = hero[y1, x0] * (1.0 - tx) + hero[y1, x1] * tx
    return top * (1.0 - ty) + bot * ty


def prepare_horizon(
    hero_height_01: np.ndarray,
    hero_bounds_m: tuple[float, float, float, float],
    relief_m: float,
    base_altitude_m: float,
    out_folder: Path,
    name: str,
    horizon_source: str = "auto",
    horizon_res: int = 512,
) -> dict[str, Any]:
    """Generate a 3x-wide coarse horizon heightmap PNG blended smoothly to the hero perimeter.

    Args:
        hero_height_01: 2D array (0..1) of the hero terrain heightfield.
        hero_bounds_m: ``(x_min_m, x_max_m, z_min_m, z_max_m)`` of the hero terrain.
        relief_m: Vertical relief range of the hero terrain in metres.
        base_altitude_m: Base altitude offset in metres (elevation at height 0).
        out_folder: Directory where ``<name>_horizon_height.png`` is written.
        name: Base asset name for output filenames.
        horizon_source: ``"auto"`` for procedural continuation or a path to an outer heightmap/build.
        horizon_res: Output grid resolution per side (default 512).
    """
    x_min, x_max, z_min, z_max = (float(v) for v in hero_bounds_m)
    hero_w_m = max(1e-3, x_max - x_min)
    hero_d_m = max(1e-3, z_max - z_min)
    outer_size_m = max(hero_w_m, hero_d_m) * 3.0
    cx = 0.5 * (x_min + x_max)
    cz = 0.5 * (z_min + z_max)
    half_outer = outer_size_m * 0.5

    res = max(64, int(horizon_res))
    xs = np.linspace(cx - half_outer, cx + half_outer, res, dtype=np.float32)
    zs = np.linspace(cz - half_outer, cz + half_outer, res, dtype=np.float32)
    grid_x, grid_z = np.meshgrid(xs, zs)

    # Normalised hero UV coords (outside [0..1] outside the hero footprint)
    u = (grid_x - x_min) / hero_w_m
    v = (grid_z - z_min) / hero_d_m
    hero_clamped = _sample_hero_bilinear(hero_height_01.astype(np.float32), u, v)

    # Signed Euclidean distance outside hero footprint in metres
    dx_out = np.maximum(0.0, np.maximum(x_min - grid_x, grid_x - x_max))
    dz_out = np.maximum(0.0, np.maximum(z_min - grid_z, grid_z - z_max))
    dist_m = np.hypot(dx_out, dz_out)
    inside = (grid_x >= x_min) & (grid_x <= x_max) & (grid_z >= z_min) & (grid_z <= z_max)

    relief = max(1e-3, float(relief_m))
    hero_m = hero_clamped * relief
    cell_m = outer_size_m / max(1, res - 1)
    collar_m = max(25.0, min(hero_w_m, hero_d_m) * 0.12)
    # Keep a 1-cell border locked to the hero perimeter, then cosine-blend over collar_m
    t = np.clip((dist_m - cell_m) / collar_m, 0.0, 1.0)
    blend = 0.5 - 0.5 * np.cos(np.pi * t)  # 0 at hero boundary, 1 beyond collar

    mode = "auto" if str(horizon_source).strip().lower() == "auto" else "external"
    external_units: str | None = None
    notes: list[str] = []
    if mode == "auto":
        # Progressively diffuse the clamped edge heights so border ridges soften into foothills
        # instead of extruding outward as straight cross-shaped bars.
        base_outer_m = images.box_blur(hero_m, max(6.0, res / 24.0))
        far_outer_m = images.box_blur(hero_m, max(18.0, res / 8.0))
        t_mid = np.clip((dist_m - cell_m) / max(collar_m * 1.5, cell_m * 4.0), 0.0, 1.0)
        t_far = np.clip((dist_m - cell_m) / max(half_outer * 0.75, collar_m * 2.0), 0.0, 1.0)
        w_mid = 0.5 - 0.5 * np.cos(np.pi * t_mid)
        w_far = 0.5 - 0.5 * np.cos(np.pi * t_far)
        cont_m = hero_m * (1.0 - w_mid) + base_outer_m * w_mid
        cont_m = cont_m * (1.0 - w_far) + far_outer_m * w_far
        # Low-frequency undulations that vanish identically at dist == 0
        freq = (2.0 * np.pi) / max(1.0, outer_size_m * 0.35)
        undul = (
            0.55 * np.sin(grid_x * freq + 0.4) * np.cos(grid_z * freq * 0.85 - 0.2)
            + 0.30 * np.sin((grid_x + grid_z) * freq * 1.6 + 1.1)
            + 0.15 * np.cos((grid_x - grid_z) * freq * 2.3)
        )
        undul_amp_m = relief * 0.08
        fade_out = np.clip(dist_m / max(1.0, half_outer), 0.0, 1.0)
        raw_outer_m = cont_m + undul * undul_amp_m * blend * (0.4 + 0.6 * fade_out)
        raw_seam_median_m = 0.0
    else:
        ext_arr, is_metres = _load_external_horizon(horizon_source)
        if is_metres:
            external_units = "metres"
            raw_outer_m = _resample_f32(ext_arr, res) - float(base_altitude_m)
            lo, hi = float(ext_arr.min()), float(ext_arr.max())
            notes.append(
                f"External horizon DEM is in metres ({lo:.1f}..{hi:.1f} m); "
                f"used directly relative to base_altitude_m={float(base_altitude_m):g} m."
            )
        else:
            external_units = "normalized"
            raw_outer_m = _resample_f32(ext_arr, res) * relief
        ring = (dist_m > 0.0) & (dist_m <= max(cell_m * 1.5, 1.0))
        if np.any(ring):
            raw_seam_median_m = float(np.median(np.abs(raw_outer_m[ring] - hero_m[ring])))
        else:
            raw_seam_median_m = 0.0

    # Cosine collar blend from exact hero boundary to outer heightfield
    blended_m = hero_m * (1.0 - blend) + raw_outer_m * blend

    # Depress interior smoothly well inside the hero footprint (never right at the border, so
    # vertices/pixels straddling the hero perimeter meet tangentially with zero vertical step).
    depress_m = max(2.0, 0.02 * relief)
    dist_in_x = np.minimum(grid_x - x_min, x_max - grid_x)
    dist_in_z = np.minimum(grid_z - z_min, z_max - grid_z)
    dist_in_m = np.maximum(0.0, np.minimum(dist_in_x, dist_in_z))
    inset_margin_m = max(cell_m * 2.0, min(hero_w_m, hero_d_m) * 0.02)
    inset_ramp_m = max(cell_m * 3.0, min(hero_w_m, hero_d_m) * 0.03)
    dep_t = np.clip((dist_in_m - inset_margin_m) / inset_ramp_m, 0.0, 1.0)
    dep_w = 0.5 - 0.5 * np.cos(np.pi * dep_t)
    blended_m = np.where(inside, hero_m - depress_m * dep_w, blended_m)

    # Normalise relative to hero relief scale (keeping hero zero at base_altitude_m)
    min_m = float(min(0.0, blended_m.min()))
    max_m = float(max(relief, blended_m.max()))
    span_m = max(1e-3, max_m - min_m)
    out_01 = np.clip((blended_m - min_m) / span_m, 0.0, 1.0)

    out_folder.mkdir(parents=True, exist_ok=True)
    out_path = out_folder / f"{name}_horizon_height.png"
    u16 = np.clip(np.round(out_01 * 65535.0), 0, 65535).astype(np.uint16)
    PILImage.fromarray(u16).save(out_path, format="PNG", compress_level=1)

    # Measure seam on the quantized 16-bit output at the first blended ring outside the locked cell
    # (so an extreme raw mismatch like an all-white 1800 m cliff produces a real >5 m step and fails).
    recon_m = (u16.astype(np.float32) / 65535.0) * span_m + min_m
    check_ring = (dist_m > cell_m) & (dist_m <= max(cell_m * 2.5, cell_m + 1.0))
    if np.any(check_ring):
        ring_diff = np.abs(recon_m[check_ring] - hero_m[check_ring])
        seam_median_m = float(np.median(ring_diff))
        seam_max_m = float(np.max(ring_diff))
    else:
        seam_median_m = 0.0
        seam_max_m = 0.0

    return {
        "mode": mode,
        "external_units": external_units,
        "height_file": str(out_path.resolve()),
        "resolution": res,
        "size_m": round(outer_size_m, 3),
        "center_x_m": round(cx, 3),
        "center_z_m": round(cz, 3),
        "hero_bounds_m": [round(x_min, 3), round(x_max, 3), round(z_min, 3), round(z_max, 3)],
        "relief_m": round(span_m, 3),
        "base_altitude_m": round(float(base_altitude_m) + min_m, 3),
        "depress_m": round(depress_m, 3),
        "raw_seam_median_m": round(raw_seam_median_m, 4),
        "seam_median_m": round(seam_median_m, 4),
        "seam_max_m": round(seam_max_m, 4),
        "seam_under_5m": bool(seam_median_m < 5.0),
        "notes": notes,
    }
