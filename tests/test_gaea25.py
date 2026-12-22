"""GAEA 3.0 - MCP 2.5.0 tests: faithful import, deformation measure, river bed, Blender bridge."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image as PILImage
from test_gaea24 import _build, _code, _hill, _png16

from gaea_mcp import __version__
from gaea_mcp.core import blender, manifest, scale
from gaea_mcp.core import images as im
from gaea_mcp.core.graph import edges, exports, node_kind
from gaea_mcp.core.river import find_river
from gaea_mcp.core.serializer import read_terrain
from gaea_mcp.core.skeleton import nodes
from gaea_mcp.tools import create as create_tool
from gaea_mcp.tools import exports as exports_tool
from gaea_mcp.tools import images as images_tool

SIDE = 256
WIDTH_M = 1024.0  # 4 m per pixel


def test_version():
    assert __version__ == "2.5.0"


def _valley(holes: bool = False, meadow: bool = False) -> tuple[np.ndarray, np.ndarray]:
    """A winding river that falls 20 m from the top edge to the bottom edge, and its true bed."""
    row = np.arange(SIDE)
    middle = 128 + 40 * np.sin(row / 30)
    away = np.abs(np.arange(SIDE)[None, :] - middle[:, None])
    level = 30.0 - 20.0 * row / (SIDE - 1)
    height = level[:, None] + np.maximum(0, away - 2) * 3.0
    if holes:  # few laser returns on water: the survey fills the bed with a hump
        height[90:130] = np.maximum(height[90:130], level[90:130, None] + 15)
    if meadow:  # as low as the lower river, but dry: one altitude cannot tell them apart
        height[20:60, 5:35] = 12.0
    return height.astype(np.float32), away <= 2


# -- river -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("holes", [False, True])
def test_river_joins_two_edges_in_one_piece(holes: bool):
    height, bed = _valley(holes)
    found = find_river(height, WIDTH_M)
    assert found.course[0][0] == 0 and found.course[-1][0] == SIDE - 1
    steps = np.abs(np.diff(np.array(found.course), axis=0)).max(axis=1)
    assert steps.max() == 1  # no gap
    assert all(found.mask[p] for p in found.course)
    assert (np.diff(found.profile_m) <= 1e-4).all()  # water only runs down
    assert found.fall_m == pytest.approx(20.0, abs=0.5)
    open_rows = np.r_[0:90, 130:SIDE]
    assert (found.mask & bed)[open_rows].sum() >= 0.95 * bed[open_rows].sum()
    assert found.mask.sum() <= 1.6 * bed.sum()
    assert (found.covered > 0.05) is holes and bool(found.notes) is holes


def test_river_leaves_a_low_meadow_dry():
    height, _ = _valley(meadow=True)
    assert (height <= 12.5)[30:50, 10:30].all()  # a mask by altitude takes it
    assert not find_river(height, WIDTH_M).mask[20:60, 5:35].any()


def test_carve_opens_the_bed_and_keeps_the_rest():
    height, _ = _valley(holes=True)
    height[95:125, 200:] = 400.0  # a cliff nearby
    found = find_river(height, WIDTH_M)
    opened = found.carve(height, WIDTH_M / SIDE, 1.0)
    assert (opened <= height + 1e-4).all()
    assert opened[found.mask] == pytest.approx(np.minimum(height, found.level_m - 1.0)[found.mask], abs=1e-3)
    assert np.array_equal(opened[95:125, 200:], height[95:125, 200:])
    assert np.array_equal(opened[:40, 200:], height[:40, 200:])


def test_river_ends_given_by_hand_and_errors():
    height, _ = _valley()
    turned = find_river(height, WIDTH_M, inlet=(0.5, 0.0), outlet=(0.7, 1.0))
    assert turned.course[-1][0] == SIDE - 1
    assert _code(lambda: find_river(height, WIDTH_M, inlet=(2.0, 0.0))) == "bad_point"
    assert _code(lambda: find_river(height, WIDTH_M, depth_m=0)) == "bad_arguments"
    assert _code(lambda: find_river(height[:4, :4], WIDTH_M)) == "bad_height"


def test_river_mask_action_keeps_the_scale(cfg, tmp_path: Path):
    height, _ = _valley(holes=True)
    top = float(height.max())
    source = _png16(tmp_path / "gorge.png", height / top)
    im.write_sidecar(source, {"auto_width_m": WIDTH_M, "relief_m": top, "base_altitude_m": 500.0})
    text = images_tool.river_mask(str(source), None, 0.6, None, None, None, None, True)
    made = json.loads(text)
    mask = np.asarray(PILImage.open(made["file"]))
    assert mask[0].any() and mask[-1].any()
    opened = Path(made["metadata"]["opened_height"])
    assert scale.for_output(opened) == scale.TerrainScale(WIDTH_M, top, 500.0, "input")
    assert "falls" in images_tool.river_mask(str(source), None, 0.6, None, None, None, None, False)
    lone = _png16(tmp_path / "lone.png", height / top)
    assert _code(lambda: im.make_river(str(lone))) == "no_scale"


# -- faithful import -------------------------------------------------------------------------------


def _dem(folder: Path) -> Path:
    from test_gaea23 import _write_geotiff

    return _write_geotiff(folder)


def test_faithful_height_never_meets_the_erosion(cfg, tmp_path: Path):
    source = _png16(tmp_path / "survey.png", _hill(1024))
    created = json.loads(
        create_tool.create_from_image("from_heightmap", str(source), style="faithful", detail=True)
    )
    doc = read_terrain(Path(created["file"]))
    table = nodes(doc)
    names = {s["Filename"]: node for node, s, _ in exports(doc)}
    assert {"Height", "Color", "Mask_Cliffs", "Mask_Deposits", "Mask_Flow"} <= set(names)
    before = {to: source_id for source_id, _, to, _ in edges(doc)}

    def upstream(node_id: int) -> list[str]:
        kinds = []
        while node_id in before:
            node_id = before[node_id]
            kinds.append(node_kind(table[str(node_id)] if str(node_id) in table else table[node_id]))
        return kinds

    for output in ("Height", "Color", "Mask_Cliffs"):
        assert "Erosion2" not in upstream(names[output]["Id"])
    assert "Erosion2" in upstream(names["Mask_Flow"]["Id"])


def test_from_dem_is_faithful_unless_told(cfg, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    source = _png16(tmp_path / "survey.png", _hill(1024))
    made = im.Prepared(source, 1024, 1024, "DEM", metadata={"auto_width_m": 1000.0, "relief_m": 200.0})
    monkeypatch.setattr(create_tool.im, "prepare_dem", lambda *a, **k: made)
    assert "faithful:" in create_tool.create_from_image("from_dem", str(source))
    assert "warning: style natural" in create_tool.create_from_image("from_dem", str(source), style="natural")
    assert "faithful:" not in create_tool.create_from_image("from_heightmap", str(source))


# -- deformation -----------------------------------------------------------------------------------


def _manifest_of(folder: Path, cfg) -> dict:
    job = SimpleNamespace(
        id="j0001",
        state="done",
        terrain=str(folder / ".build.terrain"),
        buildpath=str(folder),
        resolution=1024,
        seed=None,
        profile=None,
        region=None,
        variables={},
        seconds=1.0,
        outputs=[str(p) for p in sorted(folder.glob("*.png"))],
    )
    return manifest.build_manifest(job, cfg)


def test_manifest_measures_the_deformation(cfg, tmp_path: Path):
    survey = _hill()
    survey = (survey - survey.min()) / (survey.max() - survey.min())
    source = _png16(tmp_path / "survey.png", survey)
    same = _manifest_of(_build(tmp_path / "same_v001", cfg, survey, 1000.0, 500.0, source), cfg)
    assert same["fidelity"]["deformed"] is False and same["fidelity"]["max_m"] < 0.02
    assert manifest.deformation_line(same).startswith("fidelity:")
    moved = _manifest_of(_build(tmp_path / "moved_v001", cfg, survey**1.3, 1000.0, 500.0, source), cfg)
    assert moved["fidelity"]["deformed"] is True
    assert manifest.deformation_line(moved).startswith("warning: the relief was moved")
    tolerant = dataclasses.replace(cfg, deformation_warn_m=400.0)
    assert _manifest_of(tmp_path / "moved_v001", tolerant)["fidelity"]["deformed"] is False
    own = _manifest_of(_build(tmp_path / "own_v001", cfg, survey), cfg)  # nothing imported
    assert own["fidelity"] is None and manifest.deformation_line(own) is None
    assert manifest.deformation_line({"schema_version": 1}) is None  # a manifest of 2.4


# -- Blender ---------------------------------------------------------------------------------------


def test_outputs_by_role(cfg, tmp_path: Path):
    build = _build(tmp_path / "b_v001", cfg, _hill())
    found = blender.outputs_of(build)
    assert {"height", "color", "cliffs", "mask:Mask_Low_Out"} == set(found)
    (build / "Height_Out.png").unlink()
    assert _code(lambda: blender.outputs_of(build)) == "no_height"


def test_find_blender(cfg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "Blender Foundation"
    for version in ("Blender 4.5", "Blender 5.10", "Blender 5.3"):
        (root / version).mkdir(parents=True)
        (root / version / "blender.exe").write_bytes(b"")
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.delenv("ProgramW6432", raising=False)
    assert blender.find_blender(cfg).parent.name == "Blender 5.10"
    chosen = dataclasses.replace(cfg, blender_path=str(root / "Blender 4.5"))
    assert blender.find_blender(chosen).parent.name == "Blender 4.5"
    wrong = dataclasses.replace(cfg, blender_path=str(tmp_path / "nowhere.exe"))
    assert _code(lambda: blender.find_blender(wrong)) == "blender_not_found"


def _seen(spec: dict, height_m: np.ndarray) -> dict:
    return {
        "spaces": {Path(p).stem: "Non-Color" for p in spec["images"].values()},
        "missing": [],
        "relative": True,
        "size": [spec["width_m"], spec["width_m"], float(np.ptp(height_m))],
        "sun": [161.0, 55.0, 161.0, 55.0],
        "vertices": spec["vertices"] ** 2,
        "version": "test",
    }


def test_verify_finds_turned_maps_and_wrong_units():
    height = np.random.default_rng(1).random((64, 64)).astype(np.float32) * 100
    spec = {
        "images": {"height": "C:/m/h.png"},
        "width_m": 640.0,
        "relief_m": 100.0,
        "vertices": 33,
        "sun": [161.0, 55.0],
    }
    z, seen = blender.expected_grid(height, 33), _seen(spec, height)
    assert blender.verify(spec, height, seen, z)["ok"]
    for wrong in (z[::-1], z[:, ::-1], z.T, z / 100):
        assert not blender.verify(spec, height, seen, wrong)["ok"]
    colour = {**seen, "spaces": {"h": "sRGB"}}
    assert blender.verify(spec, height, colour, z)["checks"]["data_maps"] is False
    turned = {**seen, "sun": [199.0, 55.0, 161.0, 55.0]}
    assert blender.verify(spec, height, turned, z)["checks"]["sun"] is False


def test_scene_is_prepared_before_blender(cfg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Everything but Blender itself: maps copied, river opened, a scene never overwritten."""
    height, _ = _valley(holes=True)
    top = float(height.max())
    build = _build(tmp_path / "gorge_v001", cfg, height / top, WIDTH_M, top)
    monkeypatch.setattr(blender, "find_blender", lambda cfg: Path("blender.exe"))

    def run(exe: Path, args: list[str], log: Path) -> None:
        spec = json.loads(Path(args[-1]).read_text(encoding="utf-8"))
        ground = np.asarray(PILImage.open(spec["images"]["height"])).astype(np.float32) / 65535
        if args[-2] == "build":
            Path(spec["blend"]).write_bytes(b"")
            return
        np.save(spec["check_npy"], blender.expected_grid(ground * spec["relief_m"], spec["vertices"]))
        seen = {**_seen(spec, ground), "origin": spec["origin"]}
        Path(spec["check_json"]).write_text(json.dumps(seen), encoding="utf-8")

    monkeypatch.setattr(blender, "_run", run)
    text = exports_tool.to_blender(str(build), "gorge_project", "gorge")
    assert "all checks passed" in text and "river:" in text
    folder = cfg.promote_dirs[0] / "gorge_project" / "gorge_blender"
    assert _code(lambda: exports_tool.to_blender(str(build), str(tmp_path / "out"))) == "confirm_required"
    assert (folder / "gorge.blend").is_file() and len(list((folder / "maps").glob("*.png"))) == 6
    assert _code(lambda: blender.make_scene(build, folder, "gorge", cfg=cfg)) == "exists"
    assert _code(lambda: blender.make_scene(build, folder, "x", sun=(400.0, 10.0), cfg=cfg)) == "bad_sun"
