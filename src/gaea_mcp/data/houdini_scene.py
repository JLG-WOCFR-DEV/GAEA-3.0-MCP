"""Headless Houdini (``hython``) script: build a true-metre SOP HeightField + Solaris USD scene, or verify it.

Invoked by ``gaea_mcp.core.houdini`` in two separate processes:
1. ``hython houdini_scene.py build <spec.json> <result.json>`` — builds ``/obj/<name>`` (multi-tile or
   single-image HeightField volumes with named masks, ``OUT_HEIGHTFIELD``, ``convertheightfield`` polygon
   mesh with planar UVs and MaterialX colour shader, ``OUT_TERRAIN_MESH``) and ``/stage`` Solaris USD
   export (``/World/Terrain``), then saves the ``.hip``/``.hiplc``/``.hipnc`` and ``.usdc``.
2. ``hython houdini_scene.py verify <spec.json> <result.json>`` — reopens the saved scene (and USD stage)
   in a fresh ``hython`` session and measures world-space metre bounds, elevation range, and layer names.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import hou  # type: ignore[import-not-found]


def _hip_extension() -> str:
    cat = hou.licenseCategory()
    if cat == hou.licenseCategoryType.Indie:
        return ".hiplc"
    if cat in (hou.licenseCategoryType.Apprentice, hou.licenseCategoryType.ApprenticeHD):
        return ".hipnc"
    return ".hip"


def _build_material(matnet: Any, name: str, color_tex: str | None) -> Any:
    """Create a Karma/USD-compatible MaterialX surface (or Principled fallback) in ``matnet``."""
    try:
        sub = matnet.createNode("subnet", f"{name}_mtl")
        sub.setMaterialFlag(True)
        surf = sub.createNode("mtlxstandard_surface", "surface")
        surf.parm("specular_roughness").set(0.85)
        surf.parm("specular").set(0.15)
        if color_tex:
            img = sub.createNode("mtlximage", "albedo_tex")
            img.parm("file").set(color_tex)
            surf.setNamedInput("base_color", img, "out")
        else:
            surf.parmTuple("base_color").set((0.62, 0.44, 0.31))
        out = sub.createNode("subnetconnector", "surface_output")
        out.parm("connectorkind").set("output")
        out.parm("parmname").set("surface")
        out.parm("parmlabel").set("Surface")
        out.parm("parmtype").set("surface")
        out.setInput(0, surf)
        sub.layoutChildren()
        return sub
    except Exception:  # noqa: BLE001
        princ = matnet.createNode("principledshader::2.0", f"{name}_mtl")
        princ.parm("rough").set(0.85)
        if color_tex:
            princ.parm("basecolor_useTexture").set(1)
            princ.parm("basecolor_texture").set(color_tex)
        return princ


def _build_solaris_mtlx(
    ml: Any, mat_name: str, color_tex: str | None, mask_names: set[str]
) -> Any:
    """Create a mask-driven MaterialX shader inside a Solaris ``materiallibrary`` LOP.

    Exposes named ``mtlxconstant`` parameter nodes (``cliff_tint``, ``strata_tint``,
    ``strata_strength``, ``flow_tint``, ``flow_darkening``, ``roughness_base``,
    ``roughness_flow``) so downstream USD override layers can tweak lookdev in milliseconds.
    """
    sub = ml.createNode("subnet", mat_name)
    sub.setMaterialFlag(True)

    def _const_color(cname: str, rgb: tuple[float, float, float]) -> Any:
        node = sub.createNode("mtlxconstant", cname)
        if node.parm("signature"):
            node.parm("signature").set("color3")
        node.parm("value_color3r").set(rgb[0]) if node.parm("value_color3r") else None
        node.parm("value_color3g").set(rgb[1]) if node.parm("value_color3g") else None
        node.parm("value_color3b").set(rgb[2]) if node.parm("value_color3b") else None
        if node.parm("default_color3r"):
            node.parm("default_color3r").set(rgb[0])
            node.parm("default_color3g").set(rgb[1])
            node.parm("default_color3b").set(rgb[2])
        return node

    def _const_float(cname: str, val: float) -> Any:
        node = sub.createNode("mtlxconstant", cname)
        if node.parm("signature"):
            node.parm("signature").set("float")
        if node.parm("value"):
            node.parm("value").set(val)
        elif node.parm("default"):
            node.parm("default").set(val)
        return node

    cliff_tint = _const_color("cliff_tint", (1.0, 1.0, 1.0))
    strata_tint = _const_color("strata_tint", (0.76, 0.52, 0.36))
    strata_strength = _const_float("strata_strength", 0.22)
    flow_tint = _const_color("flow_tint", (0.46, 0.38, 0.32))
    flow_darkening = _const_float("flow_darkening", 0.30)
    roughness_base = _const_float("roughness_base", 0.85)
    roughness_flow = _const_float("roughness_flow", 0.50)

    if color_tex:
        base_src = sub.createNode("mtlximage", "albedo_tex")
        if base_src.parm("signature"):
            base_src.parm("signature").set("color3")
        base_src.parm("file").set(color_tex)
    else:
        base_src = _const_color("albedo_const", (0.62, 0.44, 0.31))

    tinted = sub.createNode("mtlxmultiply", "base_tinted")
    if tinted.parm("signature"):
        tinted.parm("signature").set("color3")
    tinted.setNamedInput("in1", base_src, "out")
    tinted.setNamedInput("in2", cliff_tint, "out")
    cur_color = tinted

    if "strata" in mask_names:
        strata_gp = sub.createNode("mtlxgeompropvalue", "strata_mask")
        if strata_gp.parm("signature"):
            strata_gp.parm("signature").set("float")
        strata_gp.parm("geomprop").set("strata")

        strata_mul = sub.createNode("mtlxmultiply", "strata_tinted")
        if strata_mul.parm("signature"):
            strata_mul.parm("signature").set("color3")
        strata_mul.setNamedInput("in1", cur_color, "out")
        strata_mul.setNamedInput("in2", strata_tint, "out")

        strata_amt = sub.createNode("mtlxmultiply", "strata_amt")
        if strata_amt.parm("signature"):
            strata_amt.parm("signature").set("float")
        strata_amt.setNamedInput("in1", strata_gp, "out")
        strata_amt.setNamedInput("in2", strata_strength, "out")

        strata_mix = sub.createNode("mtlxmix", "strata_mix")
        if strata_mix.parm("signature"):
            strata_mix.parm("signature").set("color3")
        strata_mix.setNamedInput("bg", cur_color, "out")
        strata_mix.setNamedInput("fg", strata_mul, "out")
        strata_mix.setNamedInput("mix", strata_amt, "out")
        cur_color = strata_mix

    cur_rough = roughness_base
    if "flow" in mask_names:
        flow_gp = sub.createNode("mtlxgeompropvalue", "flow_mask")
        if flow_gp.parm("signature"):
            flow_gp.parm("signature").set("float")
        flow_gp.parm("geomprop").set("flow")

        flow_mul = sub.createNode("mtlxmultiply", "flow_tinted")
        if flow_mul.parm("signature"):
            flow_mul.parm("signature").set("color3")
        flow_mul.setNamedInput("in1", cur_color, "out")
        flow_mul.setNamedInput("in2", flow_tint, "out")

        flow_amt = sub.createNode("mtlxmultiply", "flow_amt")
        if flow_amt.parm("signature"):
            flow_amt.parm("signature").set("float")
        flow_amt.setNamedInput("in1", flow_gp, "out")
        flow_amt.setNamedInput("in2", flow_darkening, "out")

        flow_mix = sub.createNode("mtlxmix", "flow_mix")
        if flow_mix.parm("signature"):
            flow_mix.parm("signature").set("color3")
        flow_mix.setNamedInput("bg", cur_color, "out")
        flow_mix.setNamedInput("fg", flow_mul, "out")
        flow_mix.setNamedInput("mix", flow_amt, "out")
        cur_color = flow_mix

        rough_mix = sub.createNode("mtlxmix", "roughness_mix")
        if rough_mix.parm("signature"):
            rough_mix.parm("signature").set("float")
        rough_mix.setNamedInput("bg", roughness_base, "out")
        rough_mix.setNamedInput("fg", roughness_flow, "out")
        rough_mix.setNamedInput("mix", flow_amt, "out")
        cur_rough = rough_mix

    surf = sub.createNode("mtlxstandard_surface", "surface")
    surf.parm("specular").set(0.15)
    surf.setNamedInput("base_color", cur_color, "out")
    surf.setNamedInput("specular_roughness", cur_rough, "out")

    out = sub.createNode("subnetconnector", "surface_output")
    out.parm("connectorkind").set("output")
    out.parm("parmname").set("surface")
    out.parm("parmlabel").set("Surface")
    out.parm("parmtype").set("surface")
    out.setInput(0, surf)
    sub.layoutChildren()
    return sub


def build_scene(spec: dict[str, Any]) -> dict[str, Any]:
    hou.hipFile.clear(suppress_save_prompt=True)
    name = spec["name"]
    tile_w = float(spec["tile_width_m"])
    relief_m = float(spec["relief_m"])
    base_m = float(spec.get("base_altitude_m") or 0.0)
    lod = float(spec["mesh_lod"])
    tiles: list[dict[str, Any]] = spec["tiles"]

    obj = hou.node("/obj")
    geo = obj.createNode("geo", name)
    for child in list(geo.children()):
        child.destroy()

    matnet = obj.createNode("matnet", f"{name}_materials")
    first_color = next((t.get("color") for t in tiles if t.get("color")), None)
    mtl = _build_material(matnet, name, first_color)

    merge_hf = geo.createNode("merge", "merge_heightfield_tiles")
    merge_mesh = geo.createNode("merge", "merge_mesh_tiles")

    for entry in tiles:
        tx_i, ty_i = int(entry["x"]), int(entry["y"])
        cx, cz = float(entry["center_x_m"]), float(entry["center_z_m"])
        tag = f"y{ty_i}_x{tx_i}"

        hf = geo.createNode("heightfield_file", f"hf_{tag}")
        hf.parm("filename").set(entry["height"])
        hf.parm("layer").set("height")
        hf.parm("size").set(tile_w)
        hf.parm("heightscale").set(relief_m)
        hf.parm("sampling").set(1)  # Corner sampling -> seamless tile borders
        hf.parm("rotate").set(90.0)  # North (row 0) -> -Z, East (col W-1) -> +X
        chain = hf

        for mask_name, mask_path in sorted((entry.get("masks") or {}).items()):
            mf = geo.createNode("heightfield_file", f"mask_{mask_name}_{tag}")
            mf.setInput(0, chain)
            mf.parm("filename").set(mask_path)
            mf.parm("layer").set(mask_name)
            mf.parm("size").set(tile_w)
            mf.parm("heightscale").set(1.0)
            mf.parm("sampling").set(1)
            mf.parm("rotate").set(90.0)
            chain = mf

        xf = geo.createNode("xform", f"place_{tag}")
        xf.setInput(0, chain)
        xf.parm("tx").set(cx)
        xf.parm("tz").set(cz)
        merge_hf.setNextInput(xf)

        # Convert each tile to polygon mesh with local [0..1] planar UVs so per-tile colour maps align
        conv = geo.createNode("convertheightfield", f"mesh_{tag}")
        conv.setInput(0, xf)
        conv.parm("lod").set(lod)

        uv = geo.createNode("attribwrangle", f"uv_{tag}")
        uv.setInput(0, conv)
        uv.parm("snippet").set(
            f"float u = (@P.x - ({cx!r})) / ({tile_w!r}) + 0.5;\n"
            f"float v = 0.5 - (@P.z - ({cz!r})) / ({tile_w!r});\n"
            "v@uv = set(clamp(u, 0.0, 1.0), clamp(v, 0.0, 1.0), 0.0);"
        )

        tile_color = entry.get("color")
        tile_mtl = (
            _build_material(matnet, f"{name}_{tag}", tile_color) if len(tiles) > 1 and tile_color else mtl
        )
        mat_sop = geo.createNode("material", f"mat_{tag}")
        mat_sop.setInput(0, uv)
        mat_sop.parm("shop_materialpath1").set(tile_mtl.path())

        prim_nm = geo.createNode("attribwrangle", f"name_{tag}")
        prim_nm.setInput(0, mat_sop)
        prim_nm.parm("class").set("primitive")
        prim_nm.parm("snippet").set(f's@name = "tile_{tag}";')
        merge_mesh.setNextInput(prim_nm)

    out_hf = geo.createNode("null", "OUT_HEIGHTFIELD")
    out_hf.setInput(0, merge_hf)

    horizon_spec = spec.get("horizon")
    if horizon_spec:
        hf_hor = geo.createNode("heightfield_file", "hf_horizon")
        hf_hor.parm("filename").set(horizon_spec["height_file"])
        hf_hor.parm("layer").set("height")
        hf_hor.parm("size").set(float(horizon_spec["size_m"]))
        hf_hor.parm("heightscale").set(float(horizon_spec["relief_m"]))
        hf_hor.parm("sampling").set(1)
        hf_hor.parm("rotate").set(90.0)

        xf_hor = geo.createNode("xform", "place_horizon")
        xf_hor.setInput(0, hf_hor)
        xf_hor.parm("tx").set(float(horizon_spec["center_x_m"]))
        xf_hor.parm("tz").set(float(horizon_spec["center_z_m"]))
        xf_hor.parm("ty").set(float(horizon_spec["base_altitude_m"]) - base_m)

        hor_res = float(horizon_spec["resolution"])
        hor_lod = min(1.0, max(0.25, 256.0 / max(1.0, hor_res)))
        conv_hor = geo.createNode("convertheightfield", "mesh_horizon")
        conv_hor.setInput(0, xf_hor)
        conv_hor.parm("lod").set(hor_lod)

        bx0, bx1, bz0, bz1 = (float(v) for v in horizon_spec["hero_bounds_m"])
        hor_verts = max(16.0, hor_res * hor_lod)
        hor_cell_m = float(horizon_spec["size_m"]) / max(1.0, hor_verts - 1.0)
        # Inset cut box inward by ~1.5 horizon cells so depressed skirt quads tuck under the hero border.
        inset_m = min(hor_cell_m * 1.5, min(bx1 - bx0, bz1 - bz0) * 0.25)
        cx0, cx1 = bx0 + inset_m, bx1 - inset_m
        cz0, cz1 = bz0 + inset_m, bz1 - inset_m
        cut_hor = geo.createNode("attribwrangle", "cut_horizon_interior")
        cut_hor.setInput(0, conv_hor)
        cut_hor.parm("class").set("primitive")
        cut_hor.parm("snippet").set(
            f"if (@P.x > ({cx0!r}) && @P.x < ({cx1!r}) && @P.z > ({cz0!r}) && @P.z < ({cz1!r})) "
            "{ removeprim(0, @primnum, 1); }"
        )

        hor_mtl = _build_material(matnet, f"{name}_horizon", None)
        mat_hor = geo.createNode("material", "mat_horizon")
        mat_hor.setInput(0, cut_hor)
        mat_hor.parm("shop_materialpath1").set(hor_mtl.path())

        name_hor = geo.createNode("attribwrangle", "name_horizon")
        name_hor.setInput(0, mat_hor)
        name_hor.parm("class").set("primitive")
        name_hor.parm("snippet").set('s@name = "horizon_skirt";')
        merge_mesh.setNextInput(name_hor)

    xf_alt = geo.createNode("xform", "apply_base_altitude")
    xf_alt.setInput(0, merge_mesh)
    xf_alt.parm("ty").set(base_m)

    nml = geo.createNode("normal", "normals")
    nml.setInput(0, xf_alt)

    out_mesh = geo.createNode("null", "OUT_TERRAIN_MESH")
    out_mesh.setInput(0, nml)
    out_mesh.setDisplayFlag(True)
    out_mesh.setRenderFlag(True)
    geo.layoutChildren()
    matnet.layoutChildren()

    usd_path: str | None = None
    if spec.get("write_usd", True):
        stage = hou.node("/stage")
        si = stage.createNode("sopimport", "import_terrain")
        si.parm("soppath").set(out_mesh.path())
        si.parm("enable_pathprefix").set(1)
        si.parm("pathprefix").set("/World/Terrain")
        si.parm("copycontents").set(1)
        si.parm("bindmaterials").set("createbind")

        cfg_layer = stage.createNode("configurelayer", "stage_meters")
        cfg_layer.setInput(0, si)
        cfg_layer.parm("setmetersperunit").set(1)
        cfg_layer.parm("metersperunit").set(1.0)
        cfg_layer.parm("setupaxis").set(1)
        cfg_layer.parm("upaxis").set("y")

        ml = stage.createNode("materiallibrary", "terrain_materials")
        ml.setInput(0, cfg_layer)
        ml.parm("matpathprefix").set("/World/Looks/")
        mat_total = len(tiles) + (1 if horizon_spec else 0)
        ml.parm("materials").set(mat_total)
        for idx, entry in enumerate(tiles, start=1):
            tag = f"y{int(entry['y'])}_x{int(entry['x'])}"
            mat_name = f"{name}_{tag}_mtl"
            mask_names = set((entry.get("masks") or {}).keys())
            _build_solaris_mtlx(ml, mat_name, entry.get("color"), mask_names)
            ml.parm(f"matnode{idx}").set(mat_name)
            ml.parm(f"matpath{idx}").set(f"/World/Looks/{mat_name}")
            ml.parm(f"assign{idx}").set(1)
            ml.parm(f"geopath{idx}").set(f"/World/Terrain/tile_{tag}")
        if horizon_spec:
            h_idx = len(tiles) + 1
            h_mat = f"{name}_horizon_mtl"
            _build_solaris_mtlx(ml, h_mat, None, set())
            ml.parm(f"matnode{h_idx}").set(h_mat)
            ml.parm(f"matpath{h_idx}").set(f"/World/Looks/{h_mat}")
            ml.parm(f"assign{h_idx}").set(1)
            ml.parm(f"geopath{h_idx}").set("/World/Terrain/horizon_skirt")

        rop = stage.createNode("usd_rop", "export_terrain_usd")
        rop.setInput(0, ml)
        rop.parm("savestyle").set("flattenalllayers")
        usd_path = str(Path(spec["output_dir"]) / f"{name}.usdc")
        rop.parm("lopoutput").set(usd_path)
        rop.parm("execute").pressButton()
        stage.layoutChildren()

    ext = _hip_extension()
    hip_path = str(Path(spec["output_dir"]) / f"{name}{ext}")
    hou.hipFile.save(hip_path)
    return {
        "hip_file": hip_path,
        "usd_file": usd_path,
        "houdini_version": hou.applicationVersionString(),
        "license": str(hou.licenseCategory()),
    }


def verify_scene(spec: dict[str, Any]) -> dict[str, Any]:
    hip_path = spec["hip_file"]
    hou.hipFile.load(hip_path, suppress_save_prompt=True, ignore_load_warnings=True)
    name = spec["name"]
    out_hf = hou.node(f"/obj/{name}/OUT_HEIGHTFIELD")
    out_mesh = hou.node(f"/obj/{name}/OUT_TERRAIN_MESH")
    if out_hf is None or out_mesh is None:
        raise RuntimeError(f"Missing OUT_HEIGHTFIELD or OUT_TERRAIN_MESH in {hip_path}")

    hf_geo = out_hf.geometry()
    layer_names = sorted({str(p.attribValue("name")) for p in hf_geo.prims()})
    hf_bbox = hf_geo.boundingBox()

    mesh_geo = out_mesh.geometry()
    mb = mesh_geo.boundingBox()
    mesh_bounds = {
        "x_min_m": round(float(mb.minvec()[0]), 3),
        "x_max_m": round(float(mb.maxvec()[0]), 3),
        "y_min_m": round(float(mb.minvec()[1]), 3),
        "y_max_m": round(float(mb.maxvec()[1]), 3),
        "z_min_m": round(float(mb.minvec()[2]), 3),
        "z_max_m": round(float(mb.maxvec()[2]), 3),
        "span_x_m": round(float(mb.sizevec()[0]), 3),
        "span_y_m": round(float(mb.sizevec()[1]), 3),
        "span_z_m": round(float(mb.sizevec()[2]), 3),
        "points": int(mesh_geo.intrinsicValue("pointcount")),
        "prims": int(mesh_geo.intrinsicValue("primitivecount")),
    }

    usd_info: dict[str, Any] | None = None
    usd_path = spec.get("usd_file")
    if usd_path and Path(usd_path).is_file():
        from pxr import Usd, UsdGeom, UsdShade  # type: ignore[import-not-found]

        st = Usd.Stage.Open(usd_path)
        bc = UsdGeom.BBoxCache(Usd.TimeCode.Default(), [UsdGeom.Tokens.default_])
        root_prim = st.GetPrimAtPath("/World/Terrain")
        if not root_prim.IsValid():
            root_prim = st.GetPseudoRoot()
        rng = bc.ComputeWorldBound(root_prim).ComputeAlignedRange()
        mn, mx = rng.GetMin(), rng.GetMax()
        looks_prim = st.GetPrimAtPath("/World/Looks")
        material_count = (
            sum(1 for p in Usd.PrimRange(looks_prim) if p.GetTypeName() == "Material")
            if looks_prim.IsValid()
            else 0
        )
        geom_prims = 0
        bound_prims = 0
        for p in Usd.PrimRange(root_prim):
            if p.IsA(UsdGeom.Gprim):
                geom_prims += 1
                mat, _ = UsdShade.MaterialBindingAPI(p).ComputeBoundMaterial()
                if mat and mat.GetPrim().IsValid():
                    bound_prims += 1
        usd_info = {
            "span_x_m": round(float(mx[0] - mn[0]), 3),
            "span_y_m": round(float(mx[1] - mn[1]), 3),
            "span_z_m": round(float(mx[2] - mn[2]), 3),
            "y_min_m": round(float(mn[1]), 3),
            "y_max_m": round(float(mx[1]), 3),
            "meters_per_unit": float(UsdGeom.GetStageMetersPerUnit(st)),
            "up_axis": str(UsdGeom.GetStageUpAxis(st)),
            "materials": material_count,
            "geom_prims": geom_prims,
            "bound_prims": bound_prims,
            "has_horizon": bool(st.GetPrimAtPath("/World/Terrain/horizon_skirt").IsValid()),
            "bytes": Path(usd_path).stat().st_size,
        }

    return {
        "layers": layer_names,
        "hf_span_x_m": round(float(hf_bbox.sizevec()[0]), 3),
        "hf_span_z_m": round(float(hf_bbox.sizevec()[2]), 3),
        "mesh": mesh_bounds,
        "usd": usd_info,
    }


def main() -> None:
    mode, spec_file, out_file = sys.argv[1], sys.argv[2], sys.argv[3]
    spec = json.loads(Path(spec_file).read_text(encoding="utf-8"))
    result = build_scene(spec) if mode == "build" else verify_scene(spec)
    Path(out_file).write_text(json.dumps(result, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
