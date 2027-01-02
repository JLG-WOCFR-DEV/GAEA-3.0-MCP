"""Export a Gaea build (single-image or tiled) into an Unreal Engine 5 Landscape package.

Supports both:
- Single/stitched Landscape mode: outputs a single ``.r16`` + ``.png`` 16-bit heightmap pair,
  Z-up macro normal map, individual 8-bit weightmaps under ``weightmaps/``, and RGBA-packed
  ``MasksA``/``MasksB`` textures.
- World Partition tiled mode (``ue_tiled=True``): outputs per-tile ``<name>_x{tx}_y{ty}.{r16,png}``
  pairs with exact UE5 centimetre locations and verifies seam deltas between adjacent tiles.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image as PILImage

from ..config import Config, get_config
from . import houdini, imaging
from .errors import GaeaError

UE_LANDSCAPE_SIZES: tuple[int, ...] = (127, 253, 505, 1009, 2017, 4033, 8129)
UE_COMPONENT_LAYOUTS: dict[int, dict[str, Any]] = {
    127: {"quads_per_section": 63, "sections_per_component": 2, "components": [1, 1]},
    253: {"quads_per_section": 63, "sections_per_component": 2, "components": [2, 2]},
    505: {"quads_per_section": 63, "sections_per_component": 2, "components": [4, 4]},
    1009: {"quads_per_section": 63, "sections_per_component": 2, "components": [8, 8]},
    2017: {"quads_per_section": 63, "sections_per_component": 2, "components": [16, 16]},
    4033: {"quads_per_section": 63, "sections_per_component": 2, "components": [32, 32]},
    8129: {"quads_per_section": 127, "sections_per_component": 2, "components": [32, 32]},
}


def pick_ue_size(src_px: int, requested: int | None = None) -> int:
    """Choose a valid UE5 Landscape resolution from ``UE_LANDSCAPE_SIZES``."""
    if requested is not None:
        if requested not in UE_LANDSCAPE_SIZES:
            valid = ", ".join(str(s) for s in UE_LANDSCAPE_SIZES)
            raise GaeaError(
                "bad_ue_size",
                f"Invalid UE5 Landscape size {requested}",
                f"use one of: {valid}",
            )
        return requested
    target = max(UE_LANDSCAPE_SIZES[0], min(int(src_px), UE_LANDSCAPE_SIZES[-1]))
    return min(UE_LANDSCAPE_SIZES, key=lambda s: (abs(s - target), s))


def ue_transform(
    width_m: float,
    relief_m: float,
    ue_size: int,
    base_altitude_m: float = 0.0,
) -> dict[str, Any]:
    """Compute exact UE5 Landscape transform in centimetres and component layout."""
    if ue_size not in UE_LANDSCAPE_SIZES:
        valid = ", ".join(str(s) for s in UE_LANDSCAPE_SIZES)
        raise GaeaError("bad_ue_size", f"Invalid UE5 Landscape size {ue_size}", f"use one of: {valid}")
    scale_xy_cm = (float(width_m) * 100.0) / float(ue_size - 1)
    scale_z_cm = (float(relief_m) * 100.0) / 512.0
    location_z_cm = (float(base_altitude_m) + float(relief_m) * 0.5) * 100.0
    return {
        "ue_size": ue_size,
        "layout": dict(UE_COMPONENT_LAYOUTS[ue_size]),
        "scale_cm": [round(scale_xy_cm, 6), round(scale_xy_cm, 6), round(scale_z_cm, 6)],
        "location_cm": [0.0, 0.0, round(location_z_cm, 6)],
    }


def _resample_f32_wh(arr: np.ndarray, out_w: int, out_h: int) -> np.ndarray:
    """Bicubic float32 resample of a 2D array to ``(out_h, out_w)`` clipped to ``0..1``."""
    data = np.ascontiguousarray(arr if arr.ndim == 2 else arr[..., 0], dtype=np.float32)
    if data.shape == (out_h, out_w):
        return np.clip(data, 0.0, 1.0)
    img = PILImage.fromarray(data, mode="F")
    resized = img.resize((out_w, out_h), PILImage.Resampling.BICUBIC)
    return np.clip(np.asarray(resized, dtype=np.float32), 0.0, 1.0)


def _resample_f32(arr: np.ndarray, size: int) -> np.ndarray:
    """Bicubic float32 resample of a 2D array to ``(size, size)`` clipped to ``0..1``."""
    return _resample_f32_wh(arr, size, size)


def _save_height_pair(h01: np.ndarray, folder: Path, stem: str) -> tuple[Path, Path]:
    """Write a 16-bit little-endian ``.r16`` and 16-bit ``.png`` heightmap pair."""
    u16 = np.clip(np.round(np.clip(h01, 0.0, 1.0) * 65535.0), 0, 65535).astype("<u2")
    r16_path = folder / f"{stem}.r16"
    png_path = folder / f"{stem}.png"
    r16_path.write_bytes(u16.tobytes())
    PILImage.fromarray(u16).save(png_path, format="PNG", compress_level=1)
    return r16_path, png_path


def _roundtrip_check(
    r16_path: Path, png_path: Path, expected_01: np.ndarray, relief_m: float
) -> dict[str, Any]:
    """Verify ``.r16`` and ``.png`` match identically and bound max height error in metres."""
    raw_r16 = np.frombuffer(r16_path.read_bytes(), dtype="<u2").reshape(expected_01.shape)
    with PILImage.open(png_path) as img:
        raw_png = np.asarray(img, dtype=np.uint16)
    exact_match = bool(np.array_equal(raw_r16, raw_png))
    recon = raw_r16.astype(np.float32) / 65535.0
    max_delta_m = float(np.max(np.abs(recon - expected_01)) * relief_m)
    return {
        "png_eq_r16": exact_match,
        "max_delta_m": round(max_delta_m, 6),
    }


def _compute_macro_normal_zup(
    h01: np.ndarray, width_m: float, relief_m: float, out_path: Path
) -> dict[str, Any]:
    """Compute a Z-up tangent-space macro normal map from ``h01`` and save as 8-bit RGB PNG."""
    cell_m = max(1e-6, float(width_m) / max(1, h01.shape[1] - 1))
    hm = h01.astype(np.float32) * float(relief_m)
    dy, dx = np.gradient(hm, cell_m)
    nx = -dx
    ny = -dy
    nz = np.ones_like(nx, dtype=np.float32)
    length = np.sqrt(nx * nx + ny * ny + nz * nz)
    length = np.where(length > 1e-8, length, 1.0)
    nx /= length
    ny /= length
    nz /= length
    norm_len = np.sqrt(nx * nx + ny * ny + nz * nz)
    unit_ok = bool(np.all(np.abs(norm_len - 1.0) < 1e-3))
    rgb = np.stack([nx * 0.5 + 0.5, ny * 0.5 + 0.5, nz * 0.5 + 0.5], axis=-1)
    u8 = np.clip(np.round(rgb * 255.0), 0, 255).astype(np.uint8)
    PILImage.fromarray(u8, mode="RGB").save(out_path, format="PNG", compress_level=1)
    return {
        "path": str(out_path.resolve()),
        "normal_unit_ok": unit_ok,
        "min_len": round(float(norm_len.min()), 6),
        "max_len": round(float(norm_len.max()), 6),
    }


def _pack_masks(masks: dict[str, np.ndarray], folder: Path, prefix: str) -> dict[str, Any]:
    """Write individual 8-bit weightmaps under ``weightmaps/`` and RGBA-packed ``MasksA``/``MasksB``."""
    names = sorted(masks.keys())
    if not names:
        return {"weightmaps": {}, "packed": {}, "unpacked_masks": []}
    wm_dir = folder / "weightmaps"
    wm_dir.mkdir(parents=True, exist_ok=True)
    weightmaps: dict[str, str] = {}
    u8_layers: dict[str, np.ndarray] = {}
    for mname in names:
        arr = np.clip(masks[mname], 0.0, 1.0)
        u8 = np.clip(np.round(arr * 255.0), 0, 255).astype(np.uint8)
        u8_layers[mname] = u8
        p = wm_dir / f"{prefix}_{mname}.png"
        PILImage.fromarray(u8, mode="L").save(p, format="PNG", compress_level=1)
        weightmaps[mname] = str(p.resolve())

    packed: dict[str, dict[str, Any]] = {}
    groups = [("MasksA", names[:4]), ("MasksB", names[4:8])]
    shape = next(iter(u8_layers.values())).shape
    for gname, gnames in groups:
        if not gnames:
            continue
        rgba = np.zeros((shape[0], shape[1], 4), dtype=np.uint8)
        channels: dict[str, str | None] = {"R": None, "G": None, "B": None, "A": None}
        for idx, ch_key in enumerate(("R", "G", "B", "A")):
            if idx < len(gnames):
                rgba[:, :, idx] = u8_layers[gnames[idx]]
                channels[ch_key] = gnames[idx]
        p = folder / f"{prefix}_{gname}.png"
        PILImage.fromarray(rgba, mode="RGBA").save(p, format="PNG", compress_level=1)
        packed[gname] = {"path": str(p.resolve()), "channels": channels}
    return {"weightmaps": weightmaps, "packed": packed, "unpacked_masks": names[8:]}


def _load_gray01(path: str | Path) -> np.ndarray:
    loaded = imaging.load_image(path)
    arr = loaded.data if loaded.data.ndim == 2 else loaded.data.mean(axis=2)
    return np.clip(arr.astype(np.float32), 0.0, 1.0)


def _stitch_grid_rect(
    entries: list[dict[str, Any]],
    kept_xs: list[int],
    kept_ys: list[int],
    out_w: int,
    out_h: int,
) -> tuple[np.ndarray, dict[str, np.ndarray]]:
    """Stitch a contiguous rectangular subset of tiled height/mask maps into ``(out_h, out_w)``."""
    nx, ny = len(kept_xs), len(kept_ys)
    per_w = max(64, math.ceil(out_w / nx))
    per_h = max(64, math.ceil(out_h / ny))
    by_xy = {(int(e["x"]), int(e["y"])): e for e in entries}
    mask_names = sorted({k for e in entries for k in (e.get("masks") or {})})

    canvas_h = np.zeros((per_h * ny, per_w * nx), dtype=np.float32)
    canvas_m = {mn: np.zeros((per_h * ny, per_w * nx), dtype=np.float32) for mn in mask_names}

    for r_idx, ty in enumerate(kept_ys):
        for c_idx, tx in enumerate(kept_xs):
            entry = by_xy[(tx, ty)]
            r0, c0 = r_idx * per_h, c_idx * per_w
            h_tile = _resample_f32_wh(_load_gray01(entry["height"]), per_w, per_h)
            canvas_h[r0 : r0 + per_h, c0 : c0 + per_w] = h_tile
            for mn in mask_names:
                mp = (entry.get("masks") or {}).get(mn)
                if mp:
                    canvas_m[mn][r0 : r0 + per_h, c0 : c0 + per_w] = _resample_f32_wh(
                        _load_gray01(mp), per_w, per_h
                    )

    stitched_h = _resample_f32_wh(canvas_h, out_w, out_h)
    stitched_m = {mn: _resample_f32_wh(arr, out_w, out_h) for mn, arr in canvas_m.items()}
    return stitched_h, stitched_m


def _stitch_grid(
    entries: list[dict[str, Any]],
    kept_xs: list[int],
    kept_ys: list[int],
    out_size: int,
) -> tuple[np.ndarray, dict[str, np.ndarray]]:
    """Stitch a square subset of tiled height/mask maps into ``(out_size, out_size)``."""
    return _stitch_grid_rect(entries, kept_xs, kept_ys, out_size, out_size)


def _clean_stale_tiles(folder: Path, name: str) -> None:
    """Remove tiled outputs from an earlier export in ``folder`` so re-exports never leave stale tiles."""
    for pattern in (
        f"{name}_x*_y*.r16",
        f"{name}_x*_y*.png",
        f"{name}_x*_y*_Masks*.png",
    ):
        for old in folder.glob(pattern):
            old.unlink(missing_ok=True)
    wm_dir = folder / "weightmaps"
    if wm_dir.is_dir():
        for old in wm_dir.glob(f"{name}_x*_y*_*.png"):
            old.unlink(missing_ok=True)


def export_unreal(
    build: Path,
    folder: Path,
    name: str,
    ue_size: int | None = None,
    tiles_x: list[int] | None = None,
    tiles_y: list[int] | None = None,
    ue_tiled: bool = False,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Export a Gaea build into a UE5 Landscape (single or tiled) package."""
    _ = cfg or get_config()
    entries, world_scale, (cols, rows), (tw, th) = houdini._classify_build_outputs(  # noqa: SLF001
        build, tiles_x, tiles_y
    )
    kept_xs = sorted({int(e["x"]) for e in entries})
    kept_ys = sorted({int(e["y"]) for e in entries})
    tile_w_m = world_scale.width_m / cols
    relief_m = world_scale.relief_m
    base_m = world_scale.base_m or 0.0
    notes: list[str] = []
    if any(e.get("color") for e in entries):
        notes.append(
            "Color map (SatMap) was not exported: UE5 Landscape materials derive colour from weightmaps "
            "(MasksA/MasksB); import the colour PNG separately if needed."
        )

    folder.mkdir(parents=True, exist_ok=True)
    _clean_stale_tiles(folder, name)
    if ue_tiled:
        src_tile_px = max(tw, th)
        size = pick_ue_size(src_tile_px, ue_size)
        if ue_size is None and size != src_tile_px:
            notes.append(
                f"Each tile was resampled from {src_tile_px} px to nearest valid UE5 size {size} px."
            )
        notes.append(
            "Each tile is a standalone UE5 Landscape actor at its location_cm with shared border vertices "
            "(0 m seam). For a single unified Landscape actor, omit ue_tiled."
        )
        base_xf = ue_transform(tile_w_m, relief_m, size, base_m)
        tile_records: list[dict[str, Any]] = []
        tile_arrays: dict[tuple[int, int], np.ndarray] = {}
        all_png_eq = True
        max_delta_m = 0.0

        contiguous_x = kept_xs == list(range(min(kept_xs), max(kept_xs) + 1))
        contiguous_y = kept_ys == list(range(min(kept_ys), max(kept_ys) + 1))
        shared_h: np.ndarray | None = None
        shared_m: dict[str, np.ndarray] = {}
        if len(entries) > 1 and contiguous_x and contiguous_y:
            # Resample the whole mosaic onto one shared vertex grid n*(size-1)+1 so adjacent tiles
            # share the exact same border row/column (0 m seam step).
            grid_w = len(kept_xs) * (size - 1) + 1
            grid_h = len(kept_ys) * (size - 1) + 1
            shared_h, shared_m = _stitch_grid_rect(entries, kept_xs, kept_ys, grid_w, grid_h)
        x_pos = {tx: idx for idx, tx in enumerate(kept_xs)}
        y_pos = {ty: idx for idx, ty in enumerate(kept_ys)}

        for entry in entries:
            tx_i, ty_i = int(entry["x"]), int(entry["y"])
            cx_m, cz_m = float(entry["center_x_m"]), float(entry["center_z_m"])
            stem = f"{name}_x{tx_i}_y{ty_i}"
            if shared_h is not None:
                r0 = y_pos[ty_i] * (size - 1)
                c0 = x_pos[tx_i] * (size - 1)
                h_res = shared_h[r0 : r0 + size, c0 : c0 + size].copy()
                t_masks = {k: arr[r0 : r0 + size, c0 : c0 + size].copy() for k, arr in shared_m.items()}
            else:
                h_res = _resample_f32(_load_gray01(entry["height"]), size)
                t_masks = {
                    k: _resample_f32(_load_gray01(v), size) for k, v in (entry.get("masks") or {}).items()
                }
            tile_arrays[(tx_i, ty_i)] = h_res
            r16_p, png_p = _save_height_pair(h_res, folder, stem)
            rt = _roundtrip_check(r16_p, png_p, h_res, relief_m)
            all_png_eq = all_png_eq and rt["png_eq_r16"]
            max_delta_m = max(max_delta_m, rt["max_delta_m"])

            packed = _pack_masks(t_masks, folder, stem)
            tile_records.append(
                {
                    "x": tx_i,
                    "y": ty_i,
                    "r16": str(r16_p.resolve()),
                    "png": str(png_p.resolve()),
                    "location_cm": [
                        round(cx_m * 100.0, 6),
                        round(cz_m * 100.0, 6),
                        base_xf["location_cm"][2],
                    ],
                    "scale_cm": list(base_xf["scale_cm"]),
                    "roundtrip": rt,
                    "masks": packed,
                }
            )

        seam_deltas: list[np.ndarray] = []
        for (tx_i, ty_i), arr in tile_arrays.items():
            if (tx_i + 1, ty_i) in tile_arrays:
                seam_deltas.append(np.abs(arr[:, -1] - tile_arrays[(tx_i + 1, ty_i)][:, 0]) * relief_m)
            if (tx_i, ty_i + 1) in tile_arrays:
                seam_deltas.append(np.abs(arr[-1, :] - tile_arrays[(tx_i, ty_i + 1)][0, :]) * relief_m)
        if seam_deltas:
            merged_seams = np.concatenate(seam_deltas)
            seam_median_m = round(float(np.median(merged_seams)), 4)
            seam_max_m = round(float(np.max(merged_seams)), 4)
        else:
            seam_median_m = 0.0
            seam_max_m = 0.0

        checks = {
            "png_eq_r16": all_png_eq,
            "height_delta_ok": max_delta_m < max(0.05, relief_m / 65535.0 * 2.0),
            "seam_median_under_1m": seam_median_m < 1.0,
            "seam_max_under_10cm": seam_max_m <= 0.1,
        }
        meta = {
            "mode": "world_partition_tiled",
            "name": name,
            "grid_tiles": [cols, rows],
            "exported_tiles": len(tile_records),
            "ue_size": size,
            "layout": base_xf["layout"],
            "tile_width_m": tile_w_m,
            "relief_m": relief_m,
            "base_altitude_m": base_m,
            "scale_cm": base_xf["scale_cm"],
            "seam_median_m": seam_median_m,
            "seam_max_m": seam_max_m,
            "max_delta_m": round(max_delta_m, 6),
            "tiles": tile_records,
            "notes": notes,
            "checks": checks,
        }
        meta_path = folder / f"{name}_ue5_meta.json"
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return {"meta_file": str(meta_path.resolve()), **meta}

    if len(kept_xs) != len(kept_ys):
        raise GaeaError(
            "non_square_tiles",
            f"Selected tile subset is {len(kept_xs)}x{len(kept_ys)} (non-square)",
            "pass ue_tiled=True for tiled Landscape export, or select a square tile subset",
        )
    contiguous_x = kept_xs == list(range(min(kept_xs), max(kept_xs) + 1))
    contiguous_y = kept_ys == list(range(min(kept_ys), max(kept_ys) + 1))
    if not (contiguous_x and contiguous_y):
        raise GaeaError(
            "non_contiguous_tiles",
            f"Selected tiles x={kept_xs}, y={kept_ys} are not contiguous",
            "pass ue_tiled=True for tiled Landscape export, or select a contiguous square subset",
        )
    span_px = max(tw * len(kept_xs), th * len(kept_ys))
    size = pick_ue_size(span_px, ue_size)
    if ue_size is None and size != span_px:
        notes.append(
            f"Resampled from {span_px} px to nearest valid UE5 Landscape size {size} px."
        )
    span_m = tile_w_m * len(kept_xs)
    xf = ue_transform(span_m, relief_m, size, base_m)

    if len(entries) == 1:
        entry = entries[0]
        h_res = _resample_f32(_load_gray01(entry["height"]), size)
        m_res = {k: _resample_f32(_load_gray01(v), size) for k, v in (entry.get("masks") or {}).items()}
    else:
        h_res, m_res = _stitch_grid(entries, kept_xs, kept_ys, size)

    r16_p, png_p = _save_height_pair(h_res, folder, name)
    rt = _roundtrip_check(r16_p, png_p, h_res, relief_m)
    norm_info = _compute_macro_normal_zup(h_res, span_m, relief_m, folder / f"{name}_macro_normal.png")
    packed = _pack_masks(m_res, folder, name)
    checks = {
        "png_eq_r16": rt["png_eq_r16"],
        "height_delta_ok": rt["max_delta_m"] < max(0.05, relief_m / 65535.0 * 2.0),
        "normal_unit_ok": norm_info["normal_unit_ok"],
    }
    meta = {
        "mode": "single",
        "name": name,
        "grid_tiles": [cols, rows],
        "exported_tiles": len(entries),
        "ue_size": size,
        "layout": xf["layout"],
        "width_m": span_m,
        "relief_m": relief_m,
        "base_altitude_m": base_m,
        "scale_cm": xf["scale_cm"],
        "location_cm": xf["location_cm"],
        "r16": str(r16_p.resolve()),
        "png": str(png_p.resolve()),
        "macro_normal": norm_info["path"],
        "masks": packed,
        "max_delta_m": rt["max_delta_m"],
        "notes": notes,
        "checks": checks,
    }
    meta_path = folder / f"{name}_ue5_meta.json"
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return {"meta_file": str(meta_path.resolve()), **meta}
