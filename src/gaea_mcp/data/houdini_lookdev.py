"""Headless ``hython`` script: build a locked Solaris lookdev rig & USD MaterialX override layer.

Invoked by ``gaea_mcp.core.lookdev``:
    hython houdini_lookdev.py <spec.json> <result.json>

Analyses the terrain USD mesh bounds and interior canyon floor channel, writes:
- ``lookdev_overrides.usda``: lightweight ``over`` layer for MaterialX shader constants.
- ``lookdev_rig.usda``: Y-up, 1 m/unit stage sublayering overrides + terrain USD with
  4 locked cameras (``cam_aerial_overview``, ``cam_canyon_eye_level``, ``cam_grazing_cliff``,
  ``cam_rim_to_floor``), a time-sampled ``cam_contact_sheet`` (frames 1..4), and a
  ``lighting`` VariantSet (``golden_grazing`` | ``neutral_overcast``).
"""

from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path
from typing import Any

from pxr import Gf, Sdf, Usd, UsdGeom, UsdLux  # type: ignore[import-not-found]

COLOR_PARMS = ("cliff_tint", "strata_tint", "flow_tint")
FLOAT_PARMS = ("strata_strength", "flow_darkening", "roughness_base", "roughness_flow")


def _collect_mesh_points(stage: Usd.Stage, max_samples: int = 250_000) -> list[tuple[float, float, float]]:
    """Collect world-space points from all ``UsdGeom.Mesh`` prims under ``/World/Terrain``."""
    root = stage.GetPrimAtPath("/World/Terrain")
    if not root.IsValid():
        root = stage.GetPseudoRoot()
    meshes = [p for p in Usd.PrimRange(root) if p.IsA(UsdGeom.Mesh)]
    if not meshes:
        return []
    xcache = UsdGeom.XformCache(Usd.TimeCode.Default())
    raw_count = 0
    for prim in meshes:
        pts_attr = UsdGeom.Mesh(prim).GetPointsAttr()
        if pts_attr:
            pts = pts_attr.Get()
            if pts:
                raw_count += len(pts)
    stride = max(1, raw_count // max_samples)
    out: list[tuple[float, float, float]] = []
    for prim in meshes:
        pts_attr = UsdGeom.Mesh(prim).GetPointsAttr()
        pts = pts_attr.Get() if pts_attr else None
        if not pts:
            continue
        xform = xcache.GetLocalToWorldTransform(prim)
        for i in range(0, len(pts), stride):
            wp = xform.Transform(Gf.Vec3d(pts[i][0], pts[i][1], pts[i][2]))
            out.append((float(wp[0]), float(wp[1]), float(wp[2])))
    return out


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round(pct * (len(s) - 1)))))
    return s[idx]


def _local_floor_height(
    pts: list[tuple[float, float, float]], x: float, z: float, radius: float, default_y: float
) -> float:
    r2 = radius * radius
    near = [py for px, py, pz in pts if (px - x) ** 2 + (pz - z) ** 2 <= r2]
    return max(near) if near else default_y


def _analyze_terrain(pts: list[tuple[float, float, float]]) -> dict[str, Any]:
    if not pts:
        raise RuntimeError("No terrain mesh vertices found in USD stage")
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    zs = [p[2] for p in pts]
    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)
    zmin, zmax = min(zs), max(zs)
    span_x = max(1.0, xmax - xmin)
    span_z = max(1.0, zmax - zmin)
    relief = max(1.0, ymax - ymin)
    x_mid = 0.5 * (xmin + xmax)
    z_mid = 0.5 * (zmin + zmax)

    # Interior corridor filter to avoid edge artifacts when locating the canyon trench.
    inner = [
        p
        for p in pts
        if (z_mid - 0.30 * span_z) <= p[2] <= (z_mid + 0.30 * span_z)
        and (xmin + 0.10 * span_x) <= p[0] <= (xmax - 0.10 * span_x)
    ] or pts
    rim_y = _percentile([p[1] for p in inner], 0.95)

    # Split Z into 5 slices and take 3rd-percentile height points to trace the canyon floor.
    z0 = z_mid - 0.30 * span_z
    z1 = z_mid + 0.30 * span_z
    slice_h = max(1.0, (z1 - z0) / 5.0)
    slices: list[dict[str, float]] = []
    for i in range(5):
        sz0 = z0 + i * slice_h
        sz1 = sz0 + slice_h
        band = [p for p in inner if sz0 <= p[2] <= sz1] or inner
        p3 = _percentile([p[1] for p in band], 0.03)
        low = [p for p in band if p[1] <= p3 + 0.04 * relief] or band
        fx = sum(p[0] for p in low) / len(low)
        fy = sum(p[1] for p in low) / len(low)
        fz = sum(p[2] for p in low) / len(low)
        slices.append({"x": fx, "y": fy, "z": fz})

    # Slices ordered from low Z (north) to high Z (south).
    north = slices[0]
    mid = slices[2]
    south = slices[4]

    probe_r = max(18.0, 0.03 * span_x)
    eye_s_y = max(
        south["y"] + max(35.0, 0.14 * relief),
        _local_floor_height(pts, south["x"], south["z"], probe_r, south["y"]) + 20.0,
    )
    eye_mid_y = max(
        mid["y"] + max(32.0, 0.15 * relief),
        _local_floor_height(pts, mid["x"], mid["z"], probe_r, mid["y"]) + 20.0,
    )

    # Grazing camera: sit slightly toward the west side of the floor, looking across at the east wall.
    wall_offset_x = min(0.22 * span_x, max(45.0, 0.10 * span_x))
    grazing_eye = (mid["x"] - wall_offset_x * 0.45, eye_mid_y + 0.06 * relief, mid["z"] + 0.06 * span_z)
    grazing_target = (mid["x"] + wall_offset_x, mid["y"] + 0.35 * relief, mid["z"] - 0.04 * span_z)

    # Ensure grazing camera clears terrain right below it.
    grazing_ground = _local_floor_height(pts, grazing_eye[0], grazing_eye[2], probe_r, mid["y"])
    grazing_eye = (grazing_eye[0], max(grazing_eye[1], grazing_ground + 20.0), grazing_eye[2])

    aerial_eye = (
        x_mid + 0.38 * span_x,
        rim_y + 0.42 * max(span_x, span_z * 0.5),
        zmax - 0.08 * span_z,
    )
    aerial_target = (mid["x"], 0.5 * (mid["y"] + rim_y), z_mid)

    canyon_eye = (south["x"], eye_s_y, south["z"])
    canyon_target = (north["x"], north["y"] + max(45.0, 0.22 * relief), north["z"])

    rim_eye = (
        mid["x"] - 0.28 * span_x,
        rim_y + max(60.0, 0.25 * relief),
        z_mid + 0.18 * span_z,
    )
    rim_ground = _local_floor_height(pts, rim_eye[0], rim_eye[2], probe_r, rim_y)
    rim_eye = (rim_eye[0], max(rim_eye[1], rim_ground + 25.0), rim_eye[2])
    rim_target = (mid["x"], mid["y"] + 15.0, z_mid - 0.12 * span_z)

    cameras = [
        {
            "name": "cam_aerial_overview",
            "label": "1. Aerial Overview (30mm)",
            "focal_mm": 30.0,
            "eye": [round(v, 3) for v in aerial_eye],
            "target": [round(v, 3) for v in aerial_target],
        },
        {
            "name": "cam_canyon_eye_level",
            "label": "2. Canyon Eye-Level (26mm)",
            "focal_mm": 26.0,
            "eye": [round(v, 3) for v in canyon_eye],
            "target": [round(v, 3) for v in canyon_target],
        },
        {
            "name": "cam_grazing_cliff",
            "label": "3. Grazing Cliff Wall (42mm)",
            "focal_mm": 42.0,
            "eye": [round(v, 3) for v in grazing_eye],
            "target": [round(v, 3) for v in grazing_target],
        },
        {
            "name": "cam_rim_to_floor",
            "label": "4. Rim-to-Floor (24mm)",
            "focal_mm": 24.0,
            "eye": [round(v, 3) for v in rim_eye],
            "target": [round(v, 3) for v in rim_target],
        },
    ]

    return {
        "bounds": {
            "x_min": round(xmin, 3),
            "x_max": round(xmax, 3),
            "y_min": round(ymin, 3),
            "y_max": round(ymax, 3),
            "z_min": round(zmin, 3),
            "z_max": round(zmax, 3),
            "span_x": round(span_x, 3),
            "span_z": round(span_z, 3),
            "relief": round(relief, 3),
            "rim_y": round(rim_y, 3),
        },
        "clip_far": round(max(span_x, span_z) * 4.0, 3),
        "cameras": cameras,
    }


def _find_material_paths(stage: Usd.Stage) -> list[str]:
    looks = stage.GetPrimAtPath("/World/Looks")
    if not looks.IsValid():
        return []
    return sorted(str(p.GetPath()) for p in Usd.PrimRange(looks) if p.GetTypeName() == "Material")


def _write_overrides_usda(
    out_path: Path, material_paths: list[str], overrides: dict[str, Any]
) -> None:
    if out_path.exists():
        out_path.unlink()
    stage = Usd.Stage.CreateNew(str(out_path))
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.y)
    UsdGeom.SetStageMetersPerUnit(stage, 1.0)
    for mpath in material_paths:
        for pname, val in overrides.items():
            if val is None:
                continue
            shader_path = f"{mpath}/{pname}"
            prim = stage.OverridePrim(shader_path)
            if pname in COLOR_PARMS:
                rgb = [float(c) for c in val]
                attr = prim.CreateAttribute("inputs:value", Sdf.ValueTypeNames.Color3f, custom=False)
                attr.Set(Gf.Vec3f(rgb[0], rgb[1], rgb[2]))
            elif pname in FLOAT_PARMS:
                attr = prim.CreateAttribute("inputs:value", Sdf.ValueTypeNames.Float, custom=False)
                attr.Set(float(val))
    stage.GetRootLayer().Save()


def _cam_matrix(eye: list[float], target: list[float]) -> Gf.Matrix4d:
    return Gf.Matrix4d().SetLookAt(
        Gf.Vec3d(eye[0], eye[1], eye[2]),
        Gf.Vec3d(target[0], target[1], target[2]),
        Gf.Vec3d(0.0, 1.0, 0.0),
    ).GetInverse()


def _distant_light_xform(azimuth_deg: float, elevation_deg: float) -> Gf.Matrix4d:
    """Orient a ``UsdLux.DistantLight`` (emitting along ``-Z``) from sun azimuth/elevation."""
    az = math.radians(azimuth_deg)
    el = math.radians(elevation_deg)
    # Direction FROM origin TO sun:
    sun_dir = Gf.Vec3d(
        math.cos(el) * math.sin(az),
        math.sin(el),
        math.cos(el) * math.cos(az),
    )
    return (
        Gf.Matrix4d()
        .SetLookAt(sun_dir * 100.0, Gf.Vec3d(0.0, 0.0, 0.0), Gf.Vec3d(0.0, 1.0, 0.0))
        .GetInverse()
    )


def _write_rig_usda(
    rig_path: Path,
    terrain_usd: Path,
    overrides_usda: Path,
    analysis: dict[str, Any],
    lighting: str,
    sun_azimuth_deg: float,
    sun_elevation_deg: float,
    exposure_mult: float,
) -> None:
    if rig_path.exists():
        rig_path.unlink()
    stage = Usd.Stage.CreateNew(str(rig_path))
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.y)
    UsdGeom.SetStageMetersPerUnit(stage, 1.0)
    stage.SetStartTimeCode(1)
    stage.SetEndTimeCode(4)

    try:
        terrain_ref = os.path.relpath(terrain_usd, rig_path.parent).replace("\\", "/")
    except ValueError:
        terrain_ref = str(terrain_usd).replace("\\", "/")
    stage.GetRootLayer().subLayerPaths = [f"./{overrides_usda.name}", terrain_ref]

    cams_scope = UsdGeom.Scope.Define(stage, "/World/Cameras")
    stage.DefinePrim(cams_scope.GetPath(), "Scope")
    clip_far = float(analysis["clip_far"])

    for cinfo in analysis["cameras"]:
        cam = UsdGeom.Camera.Define(stage, f"/World/Cameras/{cinfo['name']}")
        cam.CreateHorizontalApertureAttr(36.0)
        cam.CreateVerticalApertureAttr(20.25)
        cam.CreateFocalLengthAttr(float(cinfo["focal_mm"]))
        cam.CreateClippingRangeAttr(Gf.Vec2f(1.0, clip_far))
        xform_op = cam.AddTransformOp()
        xform_op.Set(_cam_matrix(cinfo["eye"], cinfo["target"]))

    sheet_cam = UsdGeom.Camera.Define(stage, "/World/Cameras/cam_contact_sheet")
    sheet_cam.CreateHorizontalApertureAttr(36.0)
    sheet_cam.CreateVerticalApertureAttr(20.25)
    sheet_cam.CreateClippingRangeAttr(Gf.Vec2f(1.0, clip_far))
    focal_attr = sheet_cam.CreateFocalLengthAttr()
    xf_op = sheet_cam.AddTransformOp()
    for frame_idx, cinfo in enumerate(analysis["cameras"], start=1):
        tc = Usd.TimeCode(frame_idx)
        focal_attr.Set(float(cinfo["focal_mm"]), tc)
        xf_op.Set(_cam_matrix(cinfo["eye"], cinfo["target"]), tc)

    lights_prim = stage.DefinePrim("/World/Lights", "Scope")
    vset = lights_prim.GetVariantSets().AddVariantSet("lighting")
    vset.AddVariant("golden_grazing")
    vset.AddVariant("neutral_overcast")

    vset.SetVariantSelection("golden_grazing")
    with vset.GetVariantEditContext():
        key = UsdLux.DistantLight.Define(stage, "/World/Lights/KeySun")
        key.CreateIntensityAttr(5.5 * exposure_mult)
        key.CreateAngleAttr(0.53)
        key.CreateColorAttr(Gf.Vec3f(1.0, 0.90, 0.77))
        key.AddTransformOp().Set(_distant_light_xform(sun_azimuth_deg, sun_elevation_deg))

        sky = UsdLux.DomeLight.Define(stage, "/World/Lights/SkyFill")
        sky.CreateIntensityAttr(1.6 * exposure_mult)
        sky.CreateColorAttr(Gf.Vec3f(0.70, 0.82, 0.98))

        bounce = UsdLux.DistantLight.Define(stage, "/World/Lights/CanyonBounce")
        bounce.CreateIntensityAttr(0.70 * exposure_mult)
        bounce.CreateColorAttr(Gf.Vec3f(0.88, 0.56, 0.34))
        bounce_xf = bounce.AddRotateXOp()
        bounce_xf.Set(65.0)

    vset.SetVariantSelection("neutral_overcast")
    with vset.GetVariantEditContext():
        dome = UsdLux.DomeLight.Define(stage, "/World/Lights/NeutralDome")
        dome.CreateIntensityAttr(1.8 * exposure_mult)
        dome.CreateColorAttr(Gf.Vec3f(1.0, 1.0, 1.0))

    vset.SetVariantSelection(lighting)
    stage.GetRootLayer().Save()


def main() -> None:
    spec_file, out_file = sys.argv[1], sys.argv[2]
    spec = json.loads(Path(spec_file).read_text(encoding="utf-8"))
    terrain_usd = Path(spec["usd_file"]).resolve()
    out_dir = Path(spec["output_dir"]).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    st = Usd.Stage.Open(str(terrain_usd))
    pts = _collect_mesh_points(st)
    analysis = _analyze_terrain(pts)
    material_paths = _find_material_paths(st)
    analysis["material_paths"] = material_paths
    analysis["terrain_usd"] = str(terrain_usd)
    analysis["terrain_mtime_ns"] = terrain_usd.stat().st_mtime_ns

    overrides_path = out_dir / "lookdev_overrides.usda"
    rig_path = out_dir / "lookdev_rig.usda"
    analysis_path = out_dir / ".camera_analysis.json"

    _write_overrides_usda(overrides_path, material_paths, spec.get("lookdev_params") or {})
    _write_rig_usda(
        rig_path,
        terrain_usd,
        overrides_path,
        analysis,
        lighting=spec.get("lighting", "golden_grazing"),
        sun_azimuth_deg=float(spec.get("sun_azimuth_deg", 115.0)),
        sun_elevation_deg=float(spec.get("sun_elevation_deg", 42.0)),
        exposure_mult=float(spec.get("exposure_mult", 1.0)),
    )
    analysis_path.write_text(json.dumps(analysis, indent=2), encoding="utf-8")

    result = {
        "rig_usda": str(rig_path),
        "overrides_usda": str(overrides_path),
        "analysis_json": str(analysis_path),
        "material_paths": material_paths,
        "cameras": analysis["cameras"],
        "bounds": analysis["bounds"],
    }
    Path(out_file).write_text(json.dumps(result, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
