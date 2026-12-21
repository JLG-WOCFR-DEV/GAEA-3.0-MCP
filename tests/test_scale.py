"""Physical scale must survive edits independently of pixel dimensions."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
import tifffile

from gaea_mcp.core import graph, scale, validator
from gaea_mcp.core.errors import GaeaError
from gaea_mcp.core.serializer import read_terrain
from gaea_mcp.core.skeleton import EMPTY_TERRAIN, EMPTY_TERRAIN_G3, asset
from gaea_mcp.core.templates import get_templates
from gaea_mcp.tools.create import GraphSpec, create_from_image
from gaea_mcp.tools.settings import edit_settings


@pytest.mark.parametrize("bad", [0, -1, None, True, float("inf"), float("nan"), 1e40, 1e-50, "5000"])
def test_invalid_scale(bad):
    for args in [(bad, 706), (4096, bad)]:
        with pytest.raises(GaeaError):
            scale.dimensions(*args)


@pytest.mark.parametrize("source", [EMPTY_TERRAIN, EMPTY_TERRAIN_G3])
def test_versioned_scale(source, cfg):
    original = cfg.workspace / "sandbox" / f"{source.stem}_scale_v001.terrain"
    original.write_bytes(source.read_bytes())
    before = json.loads(edit_settings("list", str(original), detail=True))
    assert before["scale"] == {"width_m": 5000, "relief_m": 2500, "ratio": 0.5}
    response = json.loads(
        edit_settings("set_scale", str(original), width_m=4096, relief_m=705.86, detail=True)
    )
    path = Path(response["file"])
    assert path != original and original.read_bytes() == source.read_bytes()
    after = json.loads(edit_settings("list", str(path), detail=True))
    assert response["scale"] == after["scale"]
    assert after["scale"]["ratio"] == pytest.approx(705.86 / 4096)
    assert "705.86" in edit_settings("list", str(path))
    for key in ("build", "profiles", "regions"):
        assert after[key] == before[key]
    saved = set(path.parent.glob("*.terrain"))
    with pytest.raises(GaeaError):
        edit_settings("set_scale", str(original), width_m=4096)
    assert set(path.parent.glob("*.terrain")) == saved


def test_scale_validation_respects_rounded_ratios():
    doc = read_terrain(EMPTY_TERRAIN_G3)
    terrain = asset(doc)["Terrain"]
    terrain.update(Width=4096, Height=706, Ratio=0.172363)
    assert scale.check(doc) is None
    terrain["Ratio"] = 0.5
    assert any(i.code == "terrain_scale" and i.level == "warning" for i in validator.validate(doc))
    assert terrain["Ratio"] == 0.5


def test_scale_preserved_in_graph_spec(cfg):
    templates = get_templates()
    spec = GraphSpec.model_validate(
        {"name": "ridge", "width_m": 4096, "relief_m": 706, "nodes": [{"id": "base", "type": "Mountain"}]}
    )
    doc = graph.from_spec(spec.model_dump(by_alias=True, exclude_none=True), templates, cfg)
    exported = graph.to_spec(doc, templates, "saved")
    restored = graph.from_spec(exported, templates, cfg)
    assert scale.read(restored) == scale.read(doc) == {"width_m": 4096, "relief_m": 706, "ratio": 0.17236328}


def test_dem_preserves_measured_scale(cfg):
    source = cfg.workspace / "sandbox" / "scale_ramp.tif"
    tifffile.imwrite(source, np.linspace(575, 1281, 512**2, dtype=np.float32).reshape(512, 512))
    result = json.loads(create_from_image("from_dem", str(source), width_m=4096, relief_m=706, detail=True))
    doc = read_terrain(Path(result["file"]))
    assert scale.read(doc) == {"width_m": 4096, "relief_m": 706, "ratio": 0.17236328}


def test_image_import_validates_pair_before_preparation():
    with pytest.raises(GaeaError) as err:
        create_from_image("from_dem", "nonexistent.tif", width_m=4096)
    assert err.value.code == "missing_argument"
