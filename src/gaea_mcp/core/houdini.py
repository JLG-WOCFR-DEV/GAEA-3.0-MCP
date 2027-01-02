"""From a Gaea build (single-image or ``N × N`` tiled) to a verified Houdini 21 SOP + Solaris USD scene.

Runs ``hython.exe`` headlessly twice:
1. Build ``/obj/<name>`` (true-metre HeightField volumes with named masks + ``OUT_HEIGHTFIELD`` +
   ``OUT_TERRAIN_MESH``) and ``/stage`` Solaris USD asset (``<name>.usdc``), then save ``.hip*``.
2. Reopen the saved ``.hip*`` (and ``.usdc``) in a fresh ``hython`` session and verify world-space
   metre spans, elevation range, and named HeightField layers against the source build.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ..config import Config, get_config
from . import imaging, tiles
from . import scale as sc
from .errors import GaeaError
from .housekeeping import build_files
from .views import output_kinds

SCRIPT = Path(__file__).resolve().parents[1] / "data" / "houdini_scene.py"
TIMEOUT_S = 600
MAX_TOTAL_MESH_SAMPLES = 2048  # default mesh preview cap across the whole assembled grid
SPAN_TOLERANCE_PCT = 0.015  # corner-sampled mesh span stays within 1.5% of analytical tile span


def _version_tuple(folder_name: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", folder_name))


def find_hython(cfg: Config | None = None, version_prefix: str | None = None) -> Path:
    """Resolve ``hython.exe`` from ``cfg.houdini_path``, ``version_prefix`` (``"21.0"``), or Program Files."""
    cfg = cfg or get_config()
    if cfg.houdini_path.strip() and not version_prefix:
        raw = Path(cfg.houdini_path.strip().strip('"'))
        candidates = [raw, raw / "bin" / "hython.exe", raw / "hython.exe"]
        found = next((c for c in candidates if c.is_file()), None)
        if found is not None:
            return found
        raise GaeaError("houdini_not_found", f"No hython.exe at {raw}", "correct GAEA_MCP_HOUDINI_PATH")

    installs: list[Path] = []
    for env_name in ("ProgramFiles", "ProgramW6432"):
        root = os.environ.get(env_name)
        if root:
            installs.extend((Path(root) / "Side Effects Software").glob("Houdini*/bin/hython.exe"))
    installs = [exe for exe in installs if exe.is_file()]
    if version_prefix:
        want = tuple(int(n) for n in re.findall(r"\d+", version_prefix))
        matching = [
            exe for exe in installs if _version_tuple(exe.parent.parent.name)[: len(want)] == want
        ]
        if not matching:
            have = ", ".join(sorted({exe.parent.parent.name for exe in installs})) or "none"
            raise GaeaError(
                "houdini_not_found",
                f"No Houdini {version_prefix} install found",
                f"installed: {have}",
            )
        return max(matching, key=lambda exe: _version_tuple(exe.parent.parent.name))
    if installs:
        return max(installs, key=lambda exe: _version_tuple(exe.parent.parent.name))
    on_path = shutil.which("hython")
    if on_path:
        return Path(on_path)
    raise GaeaError(
        "houdini_not_found",
        "Houdini (hython.exe) was not found on this computer",
        "set GAEA_MCP_HOUDINI_PATH to the full path of hython.exe",
    )


def _clean_layer_name(stem: str) -> str:
    clean = re.sub(r"_(out|layers|flow|deposits|wear)$", r"_\1", stem, flags=re.IGNORECASE)
    low = clean.lower()
    for role in ("flow", "strata", "talus", "deposits", "wear", "cliffs", "snow", "water"):
        if role in low:
            return "talus" if role == "deposits" and "talus" in low else role
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", stem.removesuffix("_Out")).strip("_").lower()
    return cleaned or "mask_layer"


def _classify_build_outputs(
    build: Path,
    tiles_x: list[int] | None = None,
    tiles_y: list[int] | None = None,
) -> tuple[list[dict[str, Any]], sc.TerrainScale, tuple[int, int], tuple[int, int]]:
    """Discover single or tiled height/color/mask outputs and compute exact world-space tile centers.

    Returns ``(tile_entries, world_scale, (grid_cols, grid_rows), (tile_w_px, tile_h_px))``.
    """
    all_images = [p for p in build_files(build) if p.suffix.lower() in imaging.IMAGE_SUFFIXES]
    if not all_images:
        raise GaeaError("no_outputs", f"No image outputs in {build}", "run build start first")

    doc = sc.terrain_of_build(build)
    kinds = output_kinds(doc) if doc is not None else {}
    logical, tile_sets = tiles.group_outputs(all_images, build)

    def role_of(vpath: Path) -> str:
        tset = tile_sets.get(vpath)
        known = kinds.get(vpath.stem.lower())
        if known in ("height", "mask", "color"):
            return known
        sub = tset.subfolder.as_posix().lower() if tset and str(tset.subfolder) != "." else ""
        low = f"{sub}/{vpath.stem.lower()}" if sub else vpath.stem.lower()
        if any(w in low for w in ("mask", "flow", "strata", "talus", "deposit", "wear", "layer")):
            return "mask"
        is_color = (
            any(imaging.is_color_file(p) for p in tset.tiles.values())
            if tset is not None
            else imaging.is_color_file(vpath)
        )
        if is_color or "color" in low or "colour" in low:
            return "color"
        return "height"

    heights = [p for p in logical if role_of(p) == "height"]
    if not heights:
        raise GaeaError(
            "no_height",
            f"No height output found in {build.name}",
            "mark a height node for export (EXR or PNG16) and build again",
        )
    primary_h = next((p for p in heights if "height" in p.as_posix().lower()), heights[0])
    colors = [p for p in logical if role_of(p) == "color"]
    primary_c = colors[0] if colors else None
    mask_paths = [p for p in logical if role_of(p) == "mask"]

    probe_file = tile_sets[primary_h].first_tile if primary_h in tile_sets else primary_h
    world_scale = sc.for_output(probe_file)

    if primary_h not in tile_sets:
        if tiles_x is not None or tiles_y is not None:
            raise GaeaError(
                "not_tiled",
                f"{build.name} is a single-image build",
                "omit tiles_x and tiles_y for single-image builds",
            )
        th, tw = imaging.image_dimensions(primary_h)
        masks_map: dict[str, str] = {}
        for mp in mask_paths:
            if mp not in tile_sets:
                mname = _clean_layer_name(mp.stem)
                if mname in masks_map:
                    mname = f"{mname}_{len(masks_map) + 1}"
                masks_map[mname] = str(mp.resolve())
        entry = {
            "x": 0,
            "y": 0,
            "center_x_m": 0.0,
            "center_z_m": 0.0,
            "height": str(primary_h.resolve()),
            "color": str(primary_c.resolve()) if primary_c and primary_c not in tile_sets else None,
            "masks": masks_map,
        }
        return [entry], world_scale, (1, 1), (tw, th)

    htset = tile_sets[primary_h]
    cols, rows = htset.cols, htset.rows
    want_x = sorted(set(tiles_x)) if tiles_x is not None else list(range(cols))
    want_y = sorted(set(tiles_y)) if tiles_y is not None else list(range(rows))
    if any(x < 0 or x >= cols for x in want_x) or any(y < 0 or y >= rows for y in want_y):
        raise GaeaError(
            "unknown_tile",
            f"Tile filter out of range for {cols}x{rows} grid",
            f"use 0-based indices x in 0..{cols - 1}, y in 0..{rows - 1}",
        )
    tile_w_m = world_scale.width_m / cols
    th, tw = imaging.image_dimensions(htset.first_tile)
    ctset = tile_sets.get(primary_c) if primary_c else None

    entries: list[dict[str, Any]] = []
    for ty in want_y:
        for tx in want_x:
            h_file = htset.tile_at(tx, ty)
            c_file = ctset.tiles.get((tx, ty)) if ctset else None
            t_masks: dict[str, str] = {}
            for mp in mask_paths:
                mtset = tile_sets.get(mp)
                if mtset and (tx, ty) in mtset.tiles:
                    mname = _clean_layer_name(mp.stem)
                    if mname in t_masks:
                        mname = f"{mname}_{len(t_masks) + 1}"
                    t_masks[mname] = str(mtset.tiles[(tx, ty)].resolve())
            entries.append(
                {
                    "x": tx,
                    "y": ty,
                    "center_x_m": (tx - (cols - 1) / 2.0) * tile_w_m,
                    "center_z_m": (ty - (rows - 1) / 2.0) * tile_w_m,
                    "height": str(h_file.resolve()),
                    "color": str(c_file.resolve()) if c_file else None,
                    "masks": t_masks,
                }
            )
    return entries, world_scale, (cols, rows), (tw, th)


def _run_hython(hython: Path, mode: str, spec_path: Path, out_path: Path) -> dict[str, Any]:
    proc = subprocess.run(  # noqa: S603 - explicit args list, no shell
        [str(hython), str(SCRIPT), mode, str(spec_path), str(out_path)],
        capture_output=True,
        text=True,
        timeout=TIMEOUT_S,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0 or not out_path.is_file():
        tail = "\n".join((proc.stderr or proc.stdout).strip().splitlines()[-12:])
        raise GaeaError(
            "houdini_failed",
            f"hython {mode} failed (exit {proc.returncode}): {tail[:300]}",
            "check Houdini licensing and output permissions",
        )
    return json.loads(out_path.read_text(encoding="utf-8"))


def make_scene(
    build: Path,
    folder: Path,
    name: str,
    usd: bool = True,
    mesh_lod: float | None = None,
    tiles_x: list[int] | None = None,
    tiles_y: list[int] | None = None,
    copy_maps: bool = False,
    houdini_version: str | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Build a Houdini SOP HeightField + Solaris USD scene from ``build`` and verify it in ``hython``."""
    cfg = cfg or get_config()
    hython = find_hython(cfg, version_prefix=houdini_version)
    entries, world_scale, (cols, rows), (tw, th) = _classify_build_outputs(build, tiles_x, tiles_y)

    kept_xs = sorted({int(e["x"]) for e in entries})
    kept_ys = sorted({int(e["y"]) for e in entries})
    tile_w_m = world_scale.width_m / cols
    expected_span_x_m = (max(kept_xs) - min(kept_xs) + 1) * tile_w_m
    expected_span_z_m = (max(kept_ys) - min(kept_ys) + 1) * tile_w_m

    max_grid_px = max(tw * len(kept_xs), th * len(kept_ys))
    if mesh_lod is None:
        lod = min(1.0, max(0.03125, MAX_TOTAL_MESH_SAMPLES / max(1, max_grid_px)))
    else:
        lod = float(mesh_lod)

    folder.mkdir(parents=True, exist_ok=True)
    if copy_maps:
        maps_dir = folder / "maps"
        maps_dir.mkdir(parents=True, exist_ok=True)
        build_resolved = build.resolve()
        copied_cache: dict[str, str] = {}
        used_dsts: set[Path] = set()

        def stage_map(src_str: str) -> str:
            if src_str not in copied_cache:
                src_p = Path(src_str).resolve()
                try:
                    rel = src_p.relative_to(build_resolved)
                except ValueError:
                    rel = Path(src_p.name)
                dst_p = (maps_dir / rel).resolve()
                if dst_p in used_dsts:
                    dst_p = (maps_dir / f"{len(used_dsts)}_{src_p.name}").resolve()
                used_dsts.add(dst_p)
                dst_p.parent.mkdir(parents=True, exist_ok=True)
                if src_p != dst_p:
                    shutil.copy2(src_p, dst_p)
                copied_cache[src_str] = str(dst_p)
            return copied_cache[src_str]

        for entry in entries:
            entry["height"] = stage_map(entry["height"])
            if entry.get("color"):
                entry["color"] = stage_map(entry["color"])
            entry["masks"] = {k: stage_map(v) for k, v in entry["masks"].items()}

    # Measure expected elevation span from the source height tiles so a flat 0 m Houdini mesh fails checks.
    sample_step = max(1, min(tw, th) // 256)
    src_min = float("inf")
    src_max = float("-inf")
    for entry in entries:
        h_loaded = imaging.load_image(Path(entry["height"]), step=sample_step)
        arr = h_loaded.data if h_loaded.data.ndim == 2 else h_loaded.data.mean(axis=2)
        src_min = min(src_min, float(arr.min()))
        src_max = max(src_max, float(arr.max()))
    source_relief_m = max(0.0, (src_max - src_min) * world_scale.relief_m) if src_max >= src_min else 0.0

    spec = {
        "name": name,
        "output_dir": str(folder.resolve()),
        "world_width_m": world_scale.width_m,
        "tile_width_m": tile_w_m,
        "relief_m": world_scale.relief_m,
        "base_altitude_m": world_scale.base_m or 0.0,
        "mesh_lod": lod,
        "write_usd": usd,
        "tiles": entries,
    }
    spec_file = folder / ".houdini_spec.json"
    out_file = folder / ".houdini_result.json"
    try:
        spec_file.write_text(json.dumps(spec, indent=2), encoding="utf-8")
        built = _run_hython(hython, "build", spec_file, out_file)
        spec["hip_file"] = built["hip_file"]
        spec["usd_file"] = built.get("usd_file")
        spec_file.write_text(json.dumps(spec, indent=2), encoding="utf-8")
        out_file.unlink(missing_ok=True)
        verified = _run_hython(hython, "verify", spec_file, out_file)
    finally:
        spec_file.unlink(missing_ok=True)
        out_file.unlink(missing_ok=True)

    mesh = verified["mesh"]
    contiguous_x = len(kept_xs) == max(kept_xs) - min(kept_xs) + 1
    contiguous_y = len(kept_ys) == max(kept_ys) - min(kept_ys) + 1
    span_y = float(mesh["span_y_m"])
    if source_relief_m > 0.5:
        relief_ok = (source_relief_m * 0.5) <= span_y <= (world_scale.relief_m * 1.01)
    else:
        relief_ok = 0.0 <= span_y <= (world_scale.relief_m * 1.01)
    checks = {
        "height_layer_present": "height" in verified["layers"],
        "span_x_matches_m": (
            abs(mesh["span_x_m"] - expected_span_x_m) <= expected_span_x_m * SPAN_TOLERANCE_PCT
            if contiguous_x
            else True
        ),
        "span_z_matches_m": (
            abs(mesh["span_z_m"] - expected_span_z_m) <= expected_span_z_m * SPAN_TOLERANCE_PCT
            if contiguous_y
            else True
        ),
        "relief_within_scale_m": relief_ok,
    }
    if usd:
        uinfo = verified.get("usd") or {}
        geom_prims = int(uinfo.get("geom_prims", 0))
        bound_prims = int(uinfo.get("bound_prims", 0))
        checks["usd_written"] = bool(uinfo.get("bytes", 0) > 0)
        checks["usd_meters_per_unit"] = uinfo.get("meters_per_unit") == 1.0
        checks["usd_up_axis_y"] = uinfo.get("up_axis") == "Y"
        checks["usd_materials_bound"] = (
            int(uinfo.get("materials", 0)) >= 1 and geom_prims >= 1 and bound_prims == geom_prims
        )

    return {
        "hip_file": built["hip_file"],
        "usd_file": built.get("usd_file"),
        "houdini_version": built["houdini_version"],
        "grid_tiles": [cols, rows],
        "assembled_tiles": len(entries),
        "tile_px": [tw, th],
        "mesh_lod": round(lod, 5),
        "scale": {
            "world_width_m": world_scale.width_m,
            "tile_width_m": tile_w_m,
            "expected_span_x_m": expected_span_x_m,
            "expected_span_z_m": expected_span_z_m,
            "relief_m": world_scale.relief_m,
            "base_altitude_m": world_scale.base_m or 0.0,
            "source": world_scale.source,
        },
        "layers": verified["layers"],
        "mesh": mesh,
        "usd": verified.get("usd"),
        "checks": checks,
    }
