"""From a build to a Blender scene: true size, data maps declared as data, river, one sun, then a check.

Author: Jérôme Le Gousse (JLG-WOCFR-DEV)

The pictures are copied next to the ``.blend`` (a sandbox build is swept after some days) and Blender runs
without a window: once to write the scene, once to open the saved file again and measure it. The heights
Blender really shows are compared with the height map, corners and vertical direction included.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import numpy as np

from ..config import Config, get_config
from . import horizon, imaging, scale
from .errors import GaeaError
from .housekeeping import build_files
from .images import read_sidecar, save_gray16
from .river import River, find_river

SCRIPT = Path(__file__).resolve().parents[1] / "data" / "blender_scene.py"
TIMEOUT_S = 420
MAX_VERTICES = 4096
BED_BELOW_M = 0.8  # the bed under the water: a survey records the surface, the real depth is unknown
ROLES = {
    "cliffs": ("cliff", "falaise", "slope"),
    "deposits": ("deposit", "eboulis", "scree", "talus"),
}


def _version(folder: Path) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", folder.name))


def find_blender(cfg: Config | None = None) -> Path:
    """``blender_path`` of the settings, else the newest install in Program Files, else the PATH."""
    cfg = cfg or get_config()
    if cfg.blender_path.strip():
        exe = Path(cfg.blender_path.strip().strip('"'))
        exe = exe / "blender.exe" if exe.is_dir() else exe
        if exe.is_file():
            return exe
        raise GaeaError("blender_not_found", f"No Blender at {exe}", "correct GAEA_MCP_BLENDER_PATH")
    found = [
        exe
        for name in ("ProgramFiles", "ProgramW6432")
        if os.environ.get(name)
        for exe in (Path(os.environ[name]) / "Blender Foundation").glob("Blender*/blender.exe")
    ]
    if found:
        return max(found, key=lambda exe: _version(exe.parent))
    on_path = shutil.which("blender")
    if on_path:
        return Path(on_path)
    raise GaeaError(
        "blender_not_found",
        "Blender was not found on this computer",
        "set GAEA_MCP_BLENDER_PATH to the full path of blender.exe",
    )


def outputs_of(build: Path) -> dict[str, Path]:
    """The pictures of a build by role: height, color, cliffs, deposits, mask:<name>."""
    files = [p for p in build_files(build) if p.suffix.lower() in imaging.IMAGE_SUFFIXES]
    files = [p for p in files if p.parent == build]
    found: dict[str, Path] = {}
    for path in files:
        name = path.stem.casefold()
        if "mask" in name or any(word in name for words in ROLES.values() for word in words):
            role = next((r for r, words in ROLES.items() if any(w in name for w in words)), None)
            found[role if role and role not in found else f"mask:{path.stem}"] = path
        elif "height" in name:
            found.setdefault("height", path)
        elif "color" in name or "colour" in name:
            found.setdefault("color", path)
    if "height" not in found:
        raise GaeaError(
            "no_height",
            f"No height output in {build.name}",
            "mark the height node with filename=Height (exports mark_node) and build again",
        )
    return found


def water_mesh(river: River, ground: np.ndarray, width_m: float) -> tuple[np.ndarray, np.ndarray]:
    """One quad per pixel of the bed, in scene metres (x east, y north, origin in the middle)."""
    rows, cols = np.nonzero(river.mask)
    n = ground.shape[1] + 1
    corner = np.stack([(rows + a) * n + cols + b for a, b in ((0, 0), (1, 0), (1, 1), (0, 1))], axis=1)
    used, index = np.unique(corner, return_inverse=True)
    index = index.reshape(-1, 4)
    level = np.repeat(river.level_m[rows, cols], 4)
    z = np.bincount(index.ravel(), level) / np.bincount(index.ravel())
    r, c = np.divmod(used, n)
    metre = width_m / ground.shape[1]
    v = np.stack([c * metre - width_m / 2, width_m / 2 - r * metre, z], axis=1).astype(np.float32)
    return v, index.astype(np.int32)


def _origin(build: Path, measured: scale.TerrainScale) -> dict[str, Any]:
    """What places the tile in the real world, from the sidecar of the imported DEM."""
    source = scale.input_of_build(build)
    meta = (read_sidecar(source) if source else None) or {}
    out: dict[str, Any] = {
        "base_altitude_m": measured.base_m,
        "width_m": measured.width_m,
        "relief_m": measured.relief_m,
    }
    crs = meta.get("crs") or {}
    corner, spacing = meta.get("origin"), meta.get("pixel_spacing")
    placed = crs.get("epsg") and crs.get("model_type") == "projected" and not meta.get("has_rotation")
    if corner and spacing and placed:
        # crop and pad keep the centre of the raster; it is the origin of the scene
        w, h = meta["raster_px"]
        out.update(
            epsg=int(crs["epsg"]),
            center_easting=corner[0] + w * spacing[0] / 2,
            center_northing=corner[1] - h * abs(spacing[1]) / 2,
        )
    return out


def _run(exe: Path, args: list[str], log: Path) -> None:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    # Strip host ACES/OCIO config so --factory-startup always has Blender's built-in Non-Color/sRGB spaces.
    env = {k: v for k, v in os.environ.items() if k.upper() != "OCIO"}
    with log.open("ab") as out:
        try:
            done = subprocess.run(  # noqa: S603 - list args, no shell
                [str(exe), "-b", *args],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                timeout=TIMEOUT_S,
                env=env,
                creationflags=flags,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise GaeaError("blender_timeout", f"Blender took over {TIMEOUT_S} s", f"see {log}") from exc
    if done.returncode:
        raise GaeaError("blender_failed", f"Blender stopped with code {done.returncode}", f"see {log}")


def expected_grid(height: np.ndarray, vertices: int) -> np.ndarray:
    """The height map at the vertices of the grid: edge to edge, bilinear between pixel centres."""
    side = height.shape[0]
    at = np.clip(np.linspace(0, side, vertices) - 0.5, 0, side - 1)
    low = np.minimum(at.astype(int), side - 2)
    part = (at - low).astype(np.float32)
    top = height[low][:, low] * (1 - part) + height[low][:, low + 1] * part
    bottom = height[low + 1][:, low] * (1 - part) + height[low + 1][:, low + 1] * part
    return top * (1 - part[:, None]) + bottom * part[:, None]


def verify(
    spec: dict[str, Any], height_m: np.ndarray, found: dict[str, Any], z: np.ndarray
) -> dict[str, Any]:
    """The checks of the reopened file. A flipped or turned map fails on the corners and on the mean gap."""
    want = expected_grid(height_m, spec["vertices"])
    gap = np.abs(z - want)
    corners = {
        name: round(float(z[r, c] - want[r, c]), 3)
        for name, r, c in (("NW", 0, 0), ("NE", 0, -1), ("SW", -1, 0), ("SE", -1, -1))
    }
    limit = max(0.02, 2e-4 * spec["relief_m"])
    data_ok = all(
        found["spaces"].get(Path(path).stem) == "Non-Color"
        for role, path in spec["images"].items()
        if role != "color"
    )
    azimuth, elevation = spec["sun"]
    lamp_az, lamp_el, sky_az, sky_el = found["sun"]
    turn = max(abs((a - azimuth + 180) % 360 - 180) for a in (lamp_az, sky_az))
    checks = {
        "heights": bool(np.isfinite(gap).all() and gap.max() <= limit),
        "corners": all(abs(v) <= limit for v in corners.values()),
        "width": abs(found["size"][0] - spec["width_m"]) < 1e-3 * spec["width_m"]
        and abs(found["size"][1] - spec["width_m"]) < 1e-3 * spec["width_m"],
        "data_maps": data_ok,
        "files": not found["missing"] and found["relative"],
        "sun": turn < 0.1 and abs(lamp_el - elevation) < 0.1 and abs(sky_el - elevation) < 0.1,
    }
    if spec.get("horizon"):
        mesh_seam = found.get("horizon_mesh_seam_median_m")
        checks["horizon_seam_under_5m"] = bool(spec["horizon"]["seam_under_5m"]) and (
            mesh_seam is None or float(mesh_seam) < 5.0
        )
    return {
        "ok": all(checks.values()),
        "checks": checks,
        "max_gap_m": round(float(np.nanmax(gap)), 4),
        "corners_m": corners,
        "relief_m": round(float(np.nanmax(z) - np.nanmin(z)), 2),
        "vertices": found["vertices"],
        "blender": found["version"],
    }


def make_scene(
    build: Path,
    folder: Path,
    name: str,
    river: bool = True,
    sun: tuple[float, float] = (161.0, 55.0),
    vertices: int | None = None,
    preview: bool = True,
    horizon_file: str | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Write ``folder/<name>.blend`` with its ``maps`` folder; returns what was made and the checks."""
    cfg = cfg or get_config()
    exe = find_blender(cfg)
    if not (0 <= sun[0] <= 360 and 0 < sun[1] <= 90):
        raise GaeaError("bad_sun", f"sun {list(sun)}", "sun=[azimuth 0..360 (180 = south), elevation 1..90]")
    pictures = outputs_of(build)
    measured = scale.for_output(pictures["height"])
    if not measured.known:
        raise GaeaError(
            "no_scale",
            "The width and relief of this build are unknown",
            "settings set_scale, then build again",
        )
    height = imaging.load_image(pictures["height"]).data
    height = (height if height.ndim == 2 else height[..., 0]).astype(np.float32)
    if height.shape[0] != height.shape[1]:
        raise GaeaError("not_square", f"The height map is {height.shape}", "build the whole terrain")
    if height.max() > 1.0001 or height.min() < -1e-4:
        raise GaeaError("bad_range", "The heights are not 0..1", "export the height as PNG16 or a 0..1 EXR")
    target = folder / f"{name}.blend"
    if target.exists():
        raise GaeaError("exists", f"{target} exists", "pass another name: a scene is never overwritten")
    maps = folder / "maps"
    maps.mkdir(parents=True, exist_ok=True)
    images: dict[str, str] = {}
    for role, path in pictures.items():
        copy = maps / f"{name}_{path.name}"
        shutil.copy2(path, copy)
        images[role] = str(copy)
    height_m = height * measured.relief_m
    notes: list[str] = []
    water: dict[str, Any] | None = None
    river_file: Path | None = None
    if river:
        try:
            metre = measured.width_m / height.shape[1]
            found = find_river(height_m, measured.width_m, max(0.6, 2e-5 * measured.relief_m))
            opened = np.clip(found.carve(height_m, metre, BED_BELOW_M), 0, measured.relief_m)
            v, f = water_mesh(found, opened, measured.width_m)
            river_file = maps / f"{name}_river.npz"
            np.savez_compressed(river_file, v=v, f=f)
            low = opened / measured.relief_m
            images["height"] = str(save_gray16(low, maps, f"{name}_Height_River"))
            images["river"] = str(save_gray16(found.mask.astype(np.float32), maps, f"{name}_Mask_River"))
            height_m = np.round(low * 65535) / 65535 * measured.relief_m
            water = {
                "length_m": round(found.length_m),
                "fall_m": round(found.fall_m, 1),
                "covered_pct": round(100 * found.covered),
                "lowered_pct": round(100 * float((height * measured.relief_m - opened > 0.5).mean()), 2),
            }
            notes += found.notes
        except GaeaError as exc:
            if exc.code != "no_river":
                raise
            notes.append(f"no river: {exc.message}")
    horizon_info: dict[str, Any] | None = None
    if horizon_file:
        half_w = measured.width_m * 0.5
        horizon_info = horizon.prepare_horizon(
            height_m / max(1e-3, measured.relief_m),
            (-half_w, half_w, -half_w, half_w),
            measured.relief_m,
            measured.base_m or 0.0,
            maps,
            name,
            horizon_source=horizon_file,
        )
        images["horizon"] = horizon_info["height_file"]
    spec: dict[str, Any] = {
        "name": name,
        "blend": str(target),
        "images": images,
        "river": str(river_file) if river_file else None,
        "horizon": horizon_info,
        "width_m": measured.width_m,
        "relief_m": measured.relief_m,
        "vertices": min(vertices or min(height.shape[0], 2048), MAX_VERTICES),
        "sun": list(sun),
        "origin": _origin(build, measured),
        "preview": str(folder / f"{name}.png") if preview else None,
        "check_json": str(maps / f"{name}_check.json"),
        "check_npy": str(maps / f"{name}_check.npy"),
        "source": str(build),
    }
    spec_file, log = maps / f"{name}_scene.json", maps / f"{name}_blender.log"
    spec_file.write_text(json.dumps(spec, indent=1, ensure_ascii=False), encoding="utf-8")
    script = ["--python-exit-code", "3", "--python", str(SCRIPT), "--"]
    _run(exe, ["--factory-startup", *script, "build", str(spec_file)], log)
    _run(exe, ["--factory-startup", str(target), *script, "check", str(spec_file)], log)
    seen = json.loads(Path(spec["check_json"]).read_text(encoding="utf-8"))
    z = np.load(spec["check_npy"])
    result = verify(spec, height_m, seen, z)
    Path(spec["check_npy"]).unlink()
    return {
        "blend": str(target),
        "preview": spec["preview"],
        "maps": len(images),
        "width_m": spec["width_m"],
        "origin": seen["origin"],
        "river": water,
        "horizon": horizon_info,
        "notes": notes,
        **result,
    }
