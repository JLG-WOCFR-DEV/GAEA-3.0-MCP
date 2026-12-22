"""GAEA 3.0 - MCP 2.4.0 tests: real scale in previews, output numbers, 3D view, overlay, compare, sheet."""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from PIL import Image as PILImage

from gaea_mcp import __version__
from gaea_mcp.core import feedback as fb
from gaea_mcp.core import graph, imaging, manifest, render3d, scale, swarm
from gaea_mcp.core import images as im
from gaea_mcp.core.errors import GaeaError
from gaea_mcp.core.serializer import dumps
from gaea_mcp.core.templates import get_templates
from gaea_mcp.tools import preview

SIDE = 128


def _png16(path: Path, data: np.ndarray) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    PILImage.fromarray((np.clip(data, 0, 1) * 65535 + 0.5).astype(np.uint16)).save(path)
    return path


def _ramp(side: int = SIDE) -> np.ndarray:
    return np.tile(np.linspace(0.0, 1.0, side, dtype=np.float32), (side, 1))


def _hill(side: int = SIDE, x: float = 0.5, y: float = 0.5) -> np.ndarray:
    at = np.linspace(0.0, 1.0, side)
    return np.exp(-((at[None, :] - x) ** 2 + (at[:, None] - y) ** 2) / 0.02).astype(np.float32)


def _build(folder: Path, cfg, height: np.ndarray, width_m=1000.0, relief_m=500.0, source=None) -> Path:
    """A finished build folder: Swarm's terrain copy, a height map, two masks and a colour map."""
    first = (
        {"id": "a", "type": "File", "params": {"FileName": str(source)}}
        if source
        else {"id": "a", "type": "Mountain"}
    )
    spec = {
        "name": folder.name,
        "width_m": width_m,
        "relief_m": relief_m,
        "nodes": [first],
        "edges": [],
        "exports": [{"node": "a", "filename": "Height", "format": "PNG16"}],
    }
    folder.mkdir(parents=True)
    doc = graph.from_spec(spec, get_templates(), cfg)
    (folder / ".build.terrain").write_text(dumps(doc), encoding="utf-8")
    _png16(folder / "Height_Out.png", height)
    _png16(folder / "Mask_Cliffs_Out.png", (height > 0.5).astype(np.float32))
    _png16(folder / "Mask_Low_Out.png", (height < 0.2).astype(np.float32))
    color = np.zeros((*height.shape, 3), dtype=np.uint8)
    color[..., 0], color[..., 1] = 160, (height * 200).astype(np.uint8)
    PILImage.fromarray(color).save(folder / "Color_Out.png")
    return folder


def _code(work) -> str:
    with pytest.raises(GaeaError) as caught:
        work()
    assert caught.value.fix
    return caught.value.code


def test_version():
    assert tuple(map(int, __version__.split("."))) >= (2, 4, 0)


# -- scale -----------------------------------------------------------------------------------------


def test_slopes_use_the_scale_of_the_build(cfg, tmp_path: Path):
    build = _build(tmp_path / "ramp_v001", cfg, _ramp(), 1000.0, 1000.0)
    found = scale.for_output(build / "Height_Out.png")
    assert (found.width_m, found.relief_m, found.source) == (1000.0, 1000.0, "terrain")
    numbers = json.loads(preview.make_preview("stats", file=str(build / "Height_Out.png"), detail=True))
    # 1000 m up over 127 of 128 cells
    assert numbers["mean_slope_deg"] == pytest.approx(math.degrees(math.atan(128 / 127)), abs=0.1)
    assert numbers["scale"]["source"] == "terrain" and numbers["relief_used_m"] == 1000.0


def test_scale_order_manifest_given_sidecar_default(cfg, tmp_path: Path):
    build = _build(tmp_path / "b_v001", cfg, _ramp())
    out = build / "Height_Out.png"
    data = {
        "scale": {"width_m": 4096.0, "relief_m": 706.0},
        "elevation": {"base_altitude_m": 575.0, "source_relief_m": 706.0},
        "job": {"region": None},
    }
    (build / manifest.MANIFEST_FILE).write_text(json.dumps(data), encoding="utf-8")
    assert scale.for_output(out) == scale.TerrainScale(4096.0, 706.0, 575.0, "manifest")
    assert scale.for_output(build / "converted" / "x.png").source == "manifest"
    data["elevation"]["source_relief_m"] = 500.0  # the terrain was rescaled: the level of 0 is unknown
    (build / manifest.MANIFEST_FILE).write_text(json.dumps(data), encoding="utf-8")
    assert scale.for_output(out).base_m is None
    assert scale.for_output(out, 10.0, 5.0).source == "given"
    assert _code(lambda: scale.for_output(out, 10.0, None)) == "missing_argument"

    lone = _png16(tmp_path / "lone" / "dem.png", _ramp())
    assert not scale.for_output(lone).known and "pass width_m" in scale.for_output(lone).text()
    meta = {"auto_width_m": 2000.0, "relief_m": 300.0, "base_altitude_m": 10.0}
    lone.with_suffix(".meta.json").write_text(json.dumps(meta), encoding="utf-8")
    assert scale.for_output(lone) == scale.TerrainScale(2000.0, 300.0, 10.0, "input")
    lone.with_suffix(".meta.json").write_text("[broken", encoding="utf-8")
    assert not scale.for_output(lone).known


def test_a_region_covers_its_share_of_the_width(cfg, tmp_path: Path):
    build = _build(tmp_path / "r_v001", cfg, _ramp(), 4000.0, 500.0)
    doc = json.loads((build / ".build.terrain").read_text(encoding="utf-8"))
    from gaea_mcp.core.skeleton import asset

    asset(doc)["Terrain"]["Regions"] = {"$values": [{"Name": "North", "ProportionateWidth": 0.25}]}
    (build / ".build.terrain").write_text(json.dumps(doc), encoding="utf-8")
    (build / ".job.json").write_text(json.dumps({"region": "North"}), encoding="utf-8")
    found = scale.for_output(build / "Height_Out.png")
    assert found.width_m == 1000.0 and found.region == "North"


def test_slope_mask_uses_the_scale_of_the_build(cfg, tmp_path: Path):
    path = str(_build(tmp_path / "m_v001", cfg, _ramp(), 1000.0, 1000.0) / "Height_Out.png")
    made, cover = im.make_mask(path, "slope", 40, 50, cfg=cfg)
    assert cover == 100.0 and "1000 m wide" in made.notes[0]  # a 45 degree ramp
    assert im.make_mask(path, "slope", 40, 50, cfg=cfg, width_m=5000, relief_m=1000)[1] == 0.0


# -- numbers ---------------------------------------------------------------------------------------


def test_height_numbers_and_warnings():
    data = _ramp()
    data[:, :20], data[:, -5:] = 0.0, 1.0
    found = imaging.stats(data)
    assert found["at_zero_pct"] == 15.62 and found["at_one_pct"] == 3.91 and found["p50"] < found["p95"]
    text = " ".join(imaging.stats_warnings(found))
    assert "clipped at 0" in text and "clipped at 1" in text
    flat = imaging.stats(np.full((64, 64), 0.4, dtype=np.float32))
    assert flat["constant"] and "constant" in imaging.stats_warnings(flat)[0]


@pytest.mark.parametrize(
    ("mask", "word"),
    [
        (np.zeros((64, 64)), "constant"),
        (_ramp(64) * 0.05, "never reaches"),
        (_ramp(64) * 0.2, "faint"),
        (np.where(_hill(64) > 0.95, 0.4, 1.0), "almost everything"),
    ],
)
def test_mask_warnings(mask, word):
    assert word in " ".join(imaging.mask_warnings(imaging.mask_stats(mask.astype(np.float32))))


def test_a_healthy_mask_and_a_single_colour():
    good = imaging.mask_stats((_ramp(64) > 0.75).astype(np.float32))
    assert good["cover_50_pct"] == 25.0 and imaging.mask_warnings(good) == []
    single = imaging.color_stats(np.full((32, 32, 3), 0.5, dtype=np.float32))
    assert "one single colour" in imaging.color_warnings(single)[0]


def test_stats_of_every_output(cfg, tmp_path: Path):
    build = _build(tmp_path / "all_v001", cfg, _hill())
    text = preview.make_preview("stats", file=str(build), output="all")
    assert text.startswith("4 outputs of all_v001") and "Mask_Cliffs: " in text and "colour" in text
    rows = json.loads(preview.make_preview("stats", file=str(build), output="all", detail=True))
    assert sorted(r["kind"] for r in rows) == ["color", "height", "mask", "mask"]


# -- 3D view ---------------------------------------------------------------------------------------


def _first_row(picture: np.ndarray, background: np.ndarray) -> int:
    """Topmost row where the picture shows terrain."""
    return int(np.argmax((np.abs(picture.astype(int) - background.astype(int)).max(axis=2) > 12).any(axis=1)))


def test_render3d_is_repeatable_and_frames_the_terrain():
    flat = scale.TerrainScale(1000.0, 300.0)
    first, info = render3d.render(_hill(), flat, size=(320, 200))
    again, _ = render3d.render(_hill(), flat, size=(320, 200))
    assert first.shape == (200, 320, 3) and np.array_equal(first, again)
    assert 25 < info["terrain_pct"] < 95 and info["looking_deg"] == 20.0
    edge = np.concatenate([first[0], first[-1], first[:, 0], first[:, -1]]).astype(int)
    assert np.ptp(edge, axis=0).max() <= 3  # nothing of the tile touches the frame


def test_render3d_projects_a_known_point_where_geometry_says():
    """A thin tower: its top must appear at the pixel the pinhole camera formula gives."""
    side, width, relief = 401, 1000.0, 200.0
    data = np.zeros((side, side), dtype=np.float32)
    data[197:204, 197:204] = 1.0
    camera = render3d.Camera(eye=(0.5, 0.95), target=(0.5, 0.5), eye_height_m=50.0)
    size = (320, 200)
    tall, info = render3d.render(data, scale.TerrainScale(width, relief), None, camera, size=size)
    bare, _ = render3d.render(data * 0 + 1e-6, scale.TerrainScale(width, relief), None, camera, size=size)
    far = 0.95 * width - (203 / (side - 1)) * width  # the near face of the tower
    pitch = math.radians(info["pitch_deg"])
    focal = 0.5 / math.tan(math.radians(render3d.EYE_FOV_DEG) / 2)
    angle = math.atan2(relief - info["eye_m"][2], far) - pitch
    expected = (0.5 - math.tan(angle) * focal) * size[1]
    middle = tall[:, 160].astype(int).sum(axis=1)
    sky = np.abs(np.diff(middle))
    assert abs(int(np.argmax(sky[:150])) - expected) <= 2, (int(np.argmax(sky[:150])), expected)
    assert not np.array_equal(tall, bare)


def test_render3d_orientation_east_is_right_when_looking_north():
    """Standing south of the map: a hill in the east of the picture appears on the right."""
    colors = np.full((SIDE, SIDE, 3), 0.5, dtype=np.float32)
    colors[:, SIDE // 2 :] = (0.9, 0.1, 0.1)
    camera = render3d.Camera(azimuth=180.0, elevation=40.0)
    picture, info = render3d.render(np.zeros((SIDE, SIDE)), scale.TerrainScale(1000, 100), colors, camera)
    red = picture[..., 0].astype(int) - picture[..., 2].astype(int) > 60
    half = picture.shape[1] // 2
    assert info["looking_deg"] == 0.0 and red[:, half:].sum() > 50 * max(1, red[:, : half - 2].sum())


def test_shadows_fall_away_from_the_sun():
    ground = np.zeros((101, 101), dtype=np.float32)
    ground[45:56, 48:53] = 20.0
    shade = render3d.cast_shadow(ground, 1.0, render3d.Sun(270.0, 45.0))  # sun in the west
    assert shade[50, 60] == 0.0 and shade[50, 40] == 1.0 and shade[50, 80] == 1.0


@settings(max_examples=12, deadline=None)
@given(
    azimuth=st.floats(0, 360),
    elevation=st.floats(5, 55),
    zoom=st.floats(0.5, 20),
    relief=st.floats(0.001, 5000),
    x=st.floats(0, 1),
    y=st.floats(0, 1),
)
def test_every_allowed_camera_gives_a_picture(azimuth, elevation, zoom, relief, x, y):
    camera = render3d.Camera(azimuth, elevation, zoom, (x, y))
    picture, info = render3d.render(
        _hill(64), scale.TerrainScale(1000.0, relief), None, camera, size=(64, 40)
    )
    assert picture.shape == (40, 64, 3) and all(math.isfinite(v) for v in info["eye_m"])


def test_camera_errors():
    where = render3d.Camera(eye=(0.5, 0.5), target=(0.5, 0.5))
    assert _code(lambda: render3d.render(_hill(), camera=where)) == "bad_camera"
    assert _code(lambda: render3d.render(_hill(), camera=render3d.Camera(elevation=89))) == "bad_camera"


# -- overlay and compare ---------------------------------------------------------------------------


def _layer(data: np.ndarray, kind="height", width=1000.0, relief=100.0, base=None) -> fb.Layer:
    return fb.Layer("X", kind, data.astype(np.float32), scale.TerrainScale(width, relief, base, "given"))


def test_overlay_paints_masks_and_reports_true_numbers():
    left, faint = (_ramp() < 0.5).astype(np.float32), (_ramp() > 0.9).astype(np.float32) * 0.1
    masks = [fb.Layer("Left", "mask", left), fb.Layer("Faint", "mask", faint)]
    picture, rows = fb.paint(np.full((SIDE, SIDE), 0.5), masks)
    assert np.argmax(picture[64, 10]) == 2  # blue on the left
    assert np.allclose(picture[64, 90], 0.5)
    assert rows[0]["cover_50_pct"] == 50.0 and rows[0]["gain"] == 1.0
    assert rows[1]["gain"] == 9.0 and rows[1]["cover_50_pct"] == 0.0  # brighter picture, honest number
    assert fb.overlaps([masks[0], masks[0]]) == [("Left", "Left", 50.0)]
    assert _code(lambda: fb.paint(left, [])) == "no_masks"
    assert _code(lambda: fb.paint(left, masks * 4)) == "too_many_masks"


def test_compare_heights_in_metres_and_volume():
    a = np.full((100, 100), 0.5)
    b = a.copy()
    b[:50] += 0.1  # +10 m on half of a 1 km square
    picture, n = fb.compare(_layer(a), _layer(b), 600)
    assert picture.ndim == 3 and n["changed_pct"] == 50.0 and n["max_raised_m"] == pytest.approx(10, abs=0.01)
    assert n["raised_m3"] == pytest.approx(5_000_000, rel=1e-3) and n["lowered_m3"] == 0
    assert n["same_scale"] and not n["identical"]
    assert fb.compare(_layer(a), _layer(a), 600)[1]["identical"]


def test_compare_heights_with_other_scales_and_altitudes():
    n = fb.compare(
        _layer(np.full((64, 64), 0.5), relief=100), _layer(np.full((64, 64), 0.25), relief=200), 300
    )[1]
    assert not n["same_scale"] and n["mean_m"] == 0.0  # 50 m both
    n = fb.compare(_layer(_ramp(), base=100.0), _layer(_ramp(), base=130.0), 300)[1]
    assert n["altitudes"] and n["mean_m"] == pytest.approx(30.0)
    n = fb.compare(_layer(_ramp(), width=1000), _layer(_ramp(), width=2000), 300)[1]
    assert "raised_m3" not in n


def test_compare_masks_colours_and_refusals():
    a, b = (_ramp() < 0.5).astype(float), (_ramp() < 0.75).astype(float)
    n = fb.compare(_layer(a, "mask"), _layer(b, "mask"), 300)[1]
    assert n["cover_50_pct"] == [50.0, 75.0] and n["gained_pct"] == 25.0 and n["lost_pct"] == 0.0
    assert n["overlap_iou"] == pytest.approx(0.667, abs=0.001)
    color = np.zeros((64, 64, 3))
    assert fb.compare(_layer(color, "color"), _layer(color, "color"), 300)[1]["identical"]
    assert _code(lambda: fb.compare(_layer(a, "mask"), _layer(b), 300)) == "different_kinds"
    assert _code(lambda: fb.compare(_layer(_ramp()), _layer(_ramp()[:64]), 300)) == "different_shapes"


# -- the tool --------------------------------------------------------------------------------------


def test_every_picture_action_on_a_build_folder(cfg, tmp_path: Path):
    source = _png16(tmp_path / "in" / "dem.png", _hill())
    before = _build(tmp_path / "one_v001", cfg, _hill(), source=source)
    after = _build(tmp_path / "two_v001", cfg, _hill() * 0.9, source=source)
    third = _build(tmp_path / "three_v001", cfg, _hill() * 0.8, source=source)
    calls = {
        "image": {},
        "render3d": {"drape": "masks", "eye": [0.1, 0.9], "sun": [90, 30]},
        "overlay": {},
        "sheet": {},
        "compare": {"others": [str(after)]},
    }
    for action, extra in calls.items():
        text, picture = preview.make_preview(action, file=str(before), size=300, **extra)
        assert picture.data[:2] == b"\xff\xd8" and "saved: " in text and len(text.splitlines()) <= 15, action
        assert "Gaea's default" not in text
    text, _ = preview.make_preview("compare", file=str(before), others=[str(after), str(third)], size=400)
    assert text.startswith("3 builds") and "three_v001" in text
    text, _ = preview.make_preview("compare", file=str(after), others=["input"])
    assert text.startswith("A = input dem.png") and "lowered up to 49.9" in text
    unchanged = preview.make_preview("compare", file=str(before), others=["input"])[0]
    assert "identical" in unchanged


def test_output_names_prefer_the_primary_port(cfg, tmp_path: Path):
    build = _build(tmp_path / "ports_v001", cfg, _hill())
    _png16(build / "Height_Deposits.png", _ramp())  # sorts before Height_Out
    assert preview.open_build(None, str(build)).pick("height").name == "Height_Out.png"
    assert preview.open_build(None, str(build)).pick("deposits").name == "Height_Deposits.png"


def test_tool_refusals(cfg, tmp_path: Path):
    build = str(_build(tmp_path / "bad_v001", cfg, _hill()))
    lone = str(_png16(tmp_path / "x" / "lone.png", _hill()))
    assert _code(lambda: preview.make_preview("compare", file=build)) == "missing_argument"
    assert _code(lambda: preview.make_preview("compare", others=["j1"])) == "missing_argument"
    assert _code(lambda: preview.make_preview("compare", file=lone, others=["input"])) == "no_input"
    assert _code(lambda: preview.make_preview("overlay", file=lone)) == "no_masks"
    assert _code(lambda: preview.make_preview("render3d", file=build, target=[2, 0])) == "bad_camera"
    assert _code(lambda: preview.make_preview("render3d", file=build, sun=[0, 1])) == "bad_sun"
    assert _code(lambda: preview.make_preview("render3d", file=build, output="Color")) == "no_height_map"
    assert "pass width_m" in preview.make_preview("image", file=lone)[0]


def test_a_job_is_found_with_its_label(cfg, tmp_path: Path):
    build = _build(tmp_path / "sweep_v001", cfg, _hill())
    job = swarm.Job("jlabel", str(build / ".build.terrain"), str(build), state="done", label="Duration=2")
    job.outputs = [str(p) for p in sorted(build.glob("*.png"))]
    jobs = swarm.get_manager().jobs
    jobs[job.id] = job
    try:
        text, _ = preview.make_preview("sheet", job="jlabel", size=300)
        assert "sheet of sweep_v001 [Duration=2]" in text
    finally:
        del jobs[job.id]
