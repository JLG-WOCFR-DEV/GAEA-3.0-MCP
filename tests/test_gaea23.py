"""GAEA 3.0 - MCP 2.3.0 tests: GeoTIFF metadata, build manifest, Bake state & project cache."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import tifffile
from PIL import Image as PILImage

from gaea_mcp import __author__, __maintainer__, __version__
from gaea_mcp.core import bake, cache, geo, graph, images, manifest, scale, swarm, validator
from gaea_mcp.core.errors import GaeaError
from gaea_mcp.core.serializer import dumps, read_terrain
from gaea_mcp.core.skeleton import asset, nodes
from gaea_mcp.core.templates import get_templates
from gaea_mcp.tools import build as build_tool
from gaea_mcp.tools import create as create_tool
from gaea_mcp.tools import files as files_tool
from gaea_mcp.tools import graph as graph_tool
from gaea_mcp.tools import inspect_tool, settings


def _write_geotiff(
    path: Path,
    grid: np.ndarray,
    *,
    pixel_scale: tuple[float, float, float] | None = None,
    tiepoint: tuple[float, float, float, float, float, float] | None = None,
    geokeys: list[int] | None = None,
    nodata: float | None = None,
) -> Path:
    extratags: list[tuple[int, int, int, object, bool]] = []
    if pixel_scale is not None:
        extratags.append((geo.TAG_MODEL_PIXEL_SCALE, 12, 3, pixel_scale, False))
    if tiepoint is not None:
        extratags.append((geo.TAG_MODEL_TIEPOINT, 12, 6, tiepoint, False))
    if geokeys is not None:
        extratags.append((geo.TAG_GEO_KEY_DIRECTORY, 3, len(geokeys), tuple(geokeys), False))
    if nodata is not None:
        text = f"{nodata}\x00".encode("ascii")
        extratags.append((geo.TAG_GDAL_NODATA, 2, len(text), text, False))
    tifffile.imwrite(path, grid.astype(np.float32), extratags=extratags)
    return path


def _projected_keys(epsg: int = 2154, linear_unit: int | None = 9001) -> list[int]:
    entries = [
        (geo.KEY_MODEL_TYPE, 0, 1, 1),
        (geo.KEY_RASTER_TYPE, 0, 1, 1),
        (geo.KEY_PROJECTED_CS_TYPE, 0, 1, epsg),
    ]
    if linear_unit is not None:
        entries.append((geo.KEY_PROJ_LINEAR_UNITS, 0, 1, linear_unit))
    flat = [1, 1, 0, len(entries)]
    for item in entries:
        flat.extend(item)
    return flat


def _geographic_keys(epsg: int = 4326) -> list[int]:
    entries = [
        (geo.KEY_MODEL_TYPE, 0, 1, 2),
        (geo.KEY_GEOGRAPHIC_TYPE, 0, 1, epsg),
        (geo.KEY_GEOG_ANGULAR_UNITS, 0, 1, 9102),
    ]
    flat = [1, 1, 0, len(entries)]
    for item in entries:
        flat.extend(item)
    return flat


def test_version_and_credits():
    assert __version__.startswith("2.")
    assert "Jérôme Le Gousse" in __maintainer__
    assert "Jérôme Le Gousse" in __author__


def test_geotiff_square_projected_auto_scale(cfg, tmp_path: Path):
    grid = np.linspace(575.0, 1281.0, 512 * 512, dtype=np.float32).reshape(512, 512)
    dem = _write_geotiff(
        tmp_path / "square_l93.tif",
        grid,
        pixel_scale=(2.0, 2.0, 0.0),
        tiepoint=(0.0, 0.0, 0.0, 960000.0, 6300000.0, 0.0),
        geokeys=_projected_keys(2154, 9001),
    )

    info = images.inspect_dem(str(dem), cfg=cfg)
    assert info["raster_px"] == [512, 512]
    assert info["pixel_spacing_m"] == [2.0, 2.0]
    assert info["extent_m"] == [1024.0, 1024.0]
    assert info["crs"]["model_type"] == "projected"
    assert info["crs"]["epsg"] == 2154
    assert info["auto_width_m"] == pytest.approx(1024.0)
    assert info["base_altitude_m"] == pytest.approx(575.0)
    assert info["relief_m"] == pytest.approx(706.0)

    # create from_dem auto-applies width_m and relief_m when CRS is projected metric
    created = json.loads(create_tool.create_from_image("from_dem", str(dem), detail=True))
    doc = read_terrain(Path(created["file"]))
    sc = scale.read(doc)
    assert sc["width_m"] == pytest.approx(1024.0)
    assert sc["relief_m"] == pytest.approx(706.0)


def test_geotiff_rectangular_crop_pad_stretch(cfg, tmp_path: Path):
    grid = np.linspace(100.0, 400.0, 512 * 640, dtype=np.float32).reshape(512, 640)
    dem = _write_geotiff(
        tmp_path / "rect_utm.tif",
        grid,
        pixel_scale=(1.5, 1.5, 0.0),
        tiepoint=(0.0, 0.0, 0.0, 500000.0, 4800000.0, 0.0),
        geokeys=_projected_keys(32631, None),  # UTM 31N inferred as metre even without linear unit key
    )

    cropped = images.prepare_dem(str(dem), name="rect_crop", size=512, fit="crop", cfg=cfg)
    assert cropped.metadata["auto_width_m"] == pytest.approx(512 * 1.5)
    assert any(t["op"] == "crop" and t["box_px"] == [64, 0, 512, 512] for t in cropped.metadata["transforms"])

    padded = images.prepare_dem(str(dem), name="rect_pad", size=512, fit="pad", cfg=cfg)
    assert padded.metadata["auto_width_m"] == pytest.approx(640 * 1.5)
    assert any(t["op"] == "pad" for t in padded.metadata["transforms"])
    assert any(t["op"] == "resize" and t["interpolation"] == "lanczos" for t in padded.metadata["transforms"])

    stretched = images.prepare_dem(str(dem), name="rect_stretch", size=512, fit="stretch", cfg=cfg)
    assert stretched.metadata["auto_width_m"] is None
    assert "stretched" in stretched.metadata["auto_scale_reason"]


def test_geotiff_nodata_holes(cfg, tmp_path: Path):
    grid = np.linspace(200.0, 500.0, 512 * 512, dtype=np.float32).reshape(512, 512)
    grid[10:20, 10:20] = -9999.0  # 100 GDAL NoData cells
    grid[30:35, 30:35] = np.nan  # 25 NaN cells
    dem = _write_geotiff(
        tmp_path / "holes.tif",
        grid,
        pixel_scale=(1.0, 1.0, 0.0),
        geokeys=_projected_keys(2154, 9001),
        nodata=-9999.0,
    )

    prepared = images.prepare_dem(str(dem), name="holes_prep", size=512, cfg=cfg)
    assert prepared.metadata["nodata_tag"] == -9999.0
    assert prepared.metadata["nodata_count"] == 125
    assert prepared.metadata["base_altitude_m"] == pytest.approx(200.0)
    assert prepared.metadata["max_altitude_m"] == pytest.approx(500.0)
    assert any(t["op"] == "nodata_fill" and t["count"] == 125 for t in prepared.metadata["transforms"])


def test_geotiff_degrees_never_auto_applies_width(cfg, tmp_path: Path):
    grid = np.linspace(0.0, 1500.0, 512 * 512, dtype=np.float32).reshape(512, 512)
    dem = _write_geotiff(
        tmp_path / "wgs84_deg.tif",
        grid,
        pixel_scale=(0.0002777778, 0.0002777778, 0.0),
        tiepoint=(0.0, 0.0, 0.0, 6.0, 44.0, 0.0),
        geokeys=_geographic_keys(4326),
    )

    info = images.inspect_dem(str(dem), cfg=cfg)
    assert info["crs"]["model_type"] == "geographic"
    assert info["crs"]["angular_unit"] == "degree"
    assert info["pixel_spacing_m"] is None
    assert info["auto_width_m"] is None
    assert "degrees" in info["auto_scale_reason"]

    created = json.loads(create_tool.create_from_image("from_dem", str(dem), detail=True))
    doc = read_terrain(Path(created["file"]))
    sc = scale.read(doc)
    # Default terrain scale is kept (NOT auto-overwritten with degree values!)
    assert sc["width_m"] != pytest.approx(512 * 0.0002777778)


def test_build_manifest_altitude_reconstruction_before_and_after_erosion(cfg, tmp_path: Path):
    # Known 512x512 DEM with exact control elevations
    y = np.linspace(0.0, 1.0, 512, dtype=np.float64)[:, None]
    x = np.linspace(0.0, 1.0, 512, dtype=np.float64)[None, :]
    base_alt, relief = 575.0, 706.0
    elev = (base_alt + relief * (0.6 * y + 0.4 * x)).astype(np.float32)
    dem = _write_geotiff(
        tmp_path / "control_dem.tif",
        elev,
        pixel_scale=(8.0, 8.0, 0.0),
        geokeys=_projected_keys(2154, 9001),
    )
    prepared = images.prepare_dem(str(dem), name="ctrl", size=512, cfg=cfg)
    assert images.sidecar_path(prepared.path).is_file()

    # Build terrain WITHOUT erosion (File -> Export)
    tpls = get_templates()
    spec_no_erosion = {
        "name": "ctrl_raw",
        "resolution": 512,
        "width_m": 4096.0,
        "relief_m": 706.0,
        "nodes": [{"id": "f", "type": "File", "params": {"FileName": str(prepared.path)}}],
        "edges": [],
        "exports": [{"node": "f", "filename": "Height", "format": "PNG16"}],
    }
    doc_raw = graph.from_spec(spec_no_erosion, tpls, cfg)
    bdir = tmp_path / "build_raw"
    bdir.mkdir()
    tpath = bdir / "ctrl_raw.terrain"
    tpath.write_text(dumps(doc_raw), encoding="utf-8")
    out_png = bdir / "Height_Out.png"
    out_png.write_bytes(prepared.path.read_bytes())

    job_raw = swarm.Job("jraw01", str(tpath), str(bdir), resolution=512, state="done", outputs=[str(out_png)])
    mpath = manifest.write_manifest(job_raw, cfg)
    assert mpath is not None and mpath.is_file()
    data = manifest.read_manifest(bdir)
    assert data is not None
    assert data["elevation"]["base_altitude_m"] == pytest.approx(575.0)
    assert data["elevation"]["source_relief_m"] == pytest.approx(706.0)
    assert data["elevation"]["has_erosion_or_modifiers"] is False
    assert data["scale"]["width_m"] == pytest.approx(4096.0)
    assert data["outputs"][0]["node_id"] == 101
    assert data["outputs"][0]["port"] == "Out"
    assert data["outputs"][0]["bit_depth"] == 16

    # Reconstruct altitudes at 5 control points within 1 uint16 quantization step
    step_m = relief / 65535.0
    with PILImage.open(out_png) as img:
        arr = np.asarray(img, dtype=np.float64) / 65535.0
    for r, c in ((0, 0), (0, 511), (511, 0), (511, 511), (256, 256)):
        got = manifest.reconstruct_altitude(float(arr[r, c]), data)
        expected = float(elev[r, c])
        assert abs(got - expected) <= step_m + 1e-4

    # Now with Erosion2: original base_altitude_m and source_relief_m are preserved identically
    spec_eroded = {
        **spec_no_erosion,
        "name": "ctrl_eroded",
        "nodes": [
            {"id": "f", "type": "File", "params": {"FileName": str(prepared.path)}},
            {"id": "e", "type": "Erosion2", "params": {"Duration": 10.0}},
        ],
        "edges": [{"from": "f", "to": "e"}],
        "exports": [{"node": "e", "filename": "Height", "format": "PNG16"}],
    }
    doc_eroded = graph.from_spec(spec_eroded, tpls, cfg)
    tpath_e = bdir / "ctrl_eroded.terrain"
    tpath_e.write_text(dumps(doc_eroded), encoding="utf-8")
    job_eroded = swarm.Job(
        "jerod1", str(tpath_e), str(bdir), resolution=512, state="done", outputs=[str(out_png)]
    )
    data_e = manifest.build_manifest(job_eroded, cfg)
    assert data_e["elevation"]["has_erosion_or_modifiers"] is True
    assert data_e["elevation"]["base_altitude_m"] == pytest.approx(575.0)
    assert data_e["elevation"]["source_relief_m"] == pytest.approx(706.0)

    # Procedural terrain without DEM records unknown_fields explicitly
    spec_proc = {
        "name": "proc_only",
        "nodes": [{"id": "m", "type": "Mountain"}],
        "exports": [{"node": "m", "filename": "Height", "format": "PNG16"}],
    }
    tpath_p = bdir / "proc_only.terrain"
    tpath_p.write_text(dumps(graph.from_spec(spec_proc, tpls, cfg)), encoding="utf-8")
    job_p = swarm.Job("jproc1", str(tpath_p), str(bdir), resolution=512, state="done", outputs=[str(out_png)])
    data_p = manifest.build_manifest(job_p, cfg)
    assert data_p["elevation"]["base_altitude_m"] is None
    assert "elevation.base_altitude_m" in data_p["unknown_fields"]

    # jobs manifest tool action
    swarm.get_manager().jobs[job_raw.id] = job_raw
    tool_json = json.loads(build_tool.read_jobs("manifest", job=job_raw.id, detail=True))
    assert tool_json["job"]["id"] == job_raw.id
    assert "manifest jraw01" in build_tool.read_jobs("manifest", job=job_raw.id, detail=False)


def test_bake_state_resolution_and_unbake(cfg):
    created = json.loads(create_tool.create_from_preset("volcano", seed=7, name="bake_test", detail=True))
    path = Path(created["file"])

    # Set BakeResolution via settings set_build
    edited = json.loads(settings.edit_settings("set_build", str(path), bake_resolution=2048, detail=True))
    path2 = Path(edited["file"])
    doc2 = read_terrain(path2)
    assert asset(doc2)["State"]["BakeResolution"] == 2048

    # Invalid bake resolution is refused
    with pytest.raises(GaeaError) as exc:
        bake.set_bake_resolution(doc2, 1500)
    assert exc.value.code == "bad_resolution"

    # Mark first node as Baked, check validator warning and inspect bake_state
    first_node = next(iter(nodes(doc2).values()))
    first_node["StateOverride"] = "Baked"
    path2.write_text(dumps(doc2), encoding="utf-8")

    issues = validator.validate(doc2, SimpleNamespace(major=3), get_templates())
    assert any(i.code == "baked_node_swarm" and i.level == "warning" for i in issues)

    state = json.loads(inspect_tool.inspect_terrain("bake_state", str(path2), detail=True))
    assert state["state_resolutions"]["bake_resolution"] == 2048
    assert len(state["baked_nodes"]) == 1
    assert state["baked_nodes"][0]["id"] == first_node["Id"]

    # Unbake via graph tool
    res = graph_tool.edit_graph("unbake", str(path2), node=first_node["Id"])
    assert "unbaked node" in res
    saved_path = Path(res.splitlines()[0].split(": ", 1)[1])
    doc3 = read_terrain(saved_path)
    assert "StateOverride" not in nodes(doc3)[str(first_node["Id"])]

    # Unbaking a non-baked node raises not_baked
    with pytest.raises(GaeaError) as exc2:
        bake.unbake_node(doc3, nodes(doc3)[str(first_node["Id"])])
    assert exc2.value.code == "not_baked"


def test_project_cache_preview_cleanup_and_guardrails(fresh_home, tmp_path: Path):
    cfg = fresh_home
    project_dir = cfg.promote_dirs[0] / "verdon_proj"
    (project_dir / "inputs").mkdir(parents=True)
    (project_dir / "outputs" / "verdon_v001").mkdir(parents=True)
    (project_dir / "previews").mkdir(parents=True)
    (project_dir / "builds" / "verdon_v001").mkdir(parents=True)
    (project_dir / "Cache").mkdir(parents=True)

    terrain_f = project_dir / "verdon_v001.terrain"
    input_f = project_dir / "inputs" / "lidar_v001.png"
    input_meta = project_dir / "inputs" / "lidar_v001.meta.json"
    output_f = project_dir / "outputs" / "verdon_v001" / "Height_Out.png"
    preview_f = project_dir / "previews" / "verdon_v001__Height.png"
    build_copy_f = project_dir / "builds" / "verdon_v001" / ".build.terrain"
    cache_f = project_dir / "Cache" / "tile0.bin"
    tmp_f = project_dir / "scratch.tmp"

    for f in (terrain_f, input_f, input_meta, output_f, preview_f, build_copy_f, cache_f, tmp_f):
        f.write_bytes(b"1234567890")

    # Outside file pointed to by an escaping symlink (if OS permits symlinks without elevation)
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("do not delete", encoding="utf-8")
    escape_link = project_dir / "escape.tmp"
    link_created = False
    try:
        os.symlink(outside_secret, escape_link)
        link_created = True
    except OSError:
        link_created = False

    # Refuse shared / protected / unknown directories
    for forbidden in (cfg.sandbox_dir, cfg.promote_dirs[0], cfg.home, cfg.gaea_path, tmp_path):
        with pytest.raises(GaeaError) as exc:
            cache.scan_project_cache(str(forbidden), cfg)
        assert exc.value.code == "cache_path_refused", forbidden

    # Active build protects its .build.terrain from cache removal
    busy_job = swarm.Job(
        "jbusy1",
        str(terrain_f),
        str(build_copy_f.parent),
        state="running",
    )
    mgr = swarm.get_manager()
    mgr.jobs[busy_job.id] = busy_job
    try:
        plan = cache.scan_project_cache("verdon_proj", cfg)
        assert plan["summary"]["terrains_count"] == 1
        assert plan["summary"]["inputs_count"] == 2
        assert plan["summary"]["outputs_count"] == 1
        assert plan["summary"]["busy_skipped_count"] == 1
        assert any(item["rel"].endswith(".build.terrain") for item in plan["busy_skipped"])
        if link_created:
            assert plan["summary"]["refused_links_count"] == 1

        # Dry run via files tool removes nothing
        preview_txt = files_tool.manage_files("cache_clean", project="verdon_proj")
        assert "cache dry run" in preview_txt
        assert preview_f.is_file() and cache_f.is_file() and tmp_f.is_file()

        # Real delete without confirm raises confirm_required
        with pytest.raises(GaeaError) as exc_conf:
            files_tool.cache_clean_for_real("verdon_proj", None, confirm=False, detail=False)
        assert exc_conf.value.code == "confirm_required"
        assert preview_f.is_file()

        # Real delete with confirm=True removes ONLY non-busy regenerable cache
        result = json.loads(files_tool.cache_clean_for_real("verdon_proj", None, confirm=True, detail=True))
        assert result["removed"] == 3  # preview_f, Cache dir, tmp_f
        assert not preview_f.exists()
        assert not cache_f.exists()
        assert not tmp_f.exists()
        # Protected files and busy build copy survive untouched!
        assert terrain_f.is_file()
        assert input_f.is_file() and input_meta.is_file()
        assert output_f.is_file()
        assert build_copy_f.is_file()
        assert outside_secret.is_file()
    finally:
        mgr.jobs.pop(busy_job.id, None)
