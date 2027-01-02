"""The Gaea 3 port: file layout, Gaea 2 rewrites, node classes, export formats, Swarm's report.

Like the other tests these need no Gaea install: a fake Gaea 3 folder is made where one is needed.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from gaea_mcp import config as config_module
from gaea_mcp import setup
from gaea_mcp.core import builddef as bd
from gaea_mcp.core import formats, g3compat, housekeeping, swarm
from gaea_mcp.core.catalog import Catalog
from gaea_mcp.core.graph import add_node, new_port
from gaea_mcp.core.skeleton import file_major, is_gaea3, new_terrain, nodes
from gaea_mcp.core.templates import NodeTemplate

DATA = Path(setup.__file__).resolve().parent / "data"


def make_fake_gaea3(folder: Path) -> Path:
    """Gaea 3's layout: Resources/Documentation/Help.json and Resources/Examples (subfolders)."""
    (folder / "Resources" / "Documentation").mkdir(parents=True)
    (folder / "Resources" / "Examples" / "Landscape").mkdir(parents=True)
    (folder / "Resources" / "Documentation" / "Help.json").write_text("[]", encoding="utf-8")
    (folder / "whatsnew.md").write_text("# Gaea 3.0.0.3000\n", encoding="utf-8")
    (folder / "Gaea.Swarm.exe").write_bytes(b"")
    shutil.copyfile(
        DATA / "empty_terrain_g3.json", folder / "Resources" / "Examples" / "Landscape" / "Empty.terrain"
    )
    return folder


@pytest.fixture
def g3_cfg(tmp_path: Path) -> config_module.Config:
    gaea = make_fake_gaea3(tmp_path / "Gaea 3")
    env = {"GAEA_PATH": str(gaea), "GAEA_MCP_HOME": str(tmp_path / "home")}
    return config_module.load_config(env, registry=lambda: [])


def template(
    name: str, ports=(("In", "PrimaryIn, Required"), ("Out", "PrimaryOut")), params=()
) -> NodeTemplate:
    return NodeTemplate(
        name=name,
        json_type=f"QuadSpinner.Gaea.Nodes.{name}, Gaea.Nodes",
        version=None,
        key_order=tuple(params),
        param_keys=tuple(params),
        ports=tuple(ports),
        instances=1,
    )


# -- install and file layout ---------------------------------------------------------------------------


def test_gaea3_install_is_detected(g3_cfg: config_module.Config) -> None:
    assert g3_cfg.major == 3
    assert g3_cfg.nodes_json.name == "Help.json"
    assert g3_cfg.examples_dir == g3_cfg.gaea_path / "Resources" / "Examples"
    assert config_module.swarm_args(g3_cfg) is config_module.SWARM_ARGS_G3


def test_new_gaea3_terrain_has_the_nested_build_definition(g3_cfg: config_module.Config) -> None:
    doc = new_terrain(g3_cfg)
    assert is_gaea3(doc) and file_major(doc) == 3
    build = bd.definition(doc)
    assert bd.nested(build)
    bd.put(build, Resolution=2048, NumberOfTiles=4, Destination="C:/out")
    assert build["Sizing"]["Resolution"] == 2048
    assert build["Tiles"]["CountPerAxis"] == 4
    assert build["Output"]["Destination"] == "C:/out"
    assert bd.resolution(doc) == 2048
    assert bd.flat(build)["NumberOfTiles"] == 4


def test_gaea2_build_definition_stays_flat(cfg) -> None:
    doc = new_terrain(cfg)
    build = bd.definition(doc)
    assert not bd.nested(build) and not is_gaea3(doc)
    bd.put(build, Resolution=1024)
    assert build["Resolution"] == 1024 and bd.get(build, "Resolution") == 1024


def test_gaea3_nodes_get_directives_and_port_display_names(g3_cfg: config_module.Config) -> None:
    doc = new_terrain(g3_cfg)
    node = add_node(doc, template("Thermal"))
    assert node["Directives"] == []
    port = new_port(node, "Deposits", "Out", display="Loose")
    assert port["DisplayName"] == "Loose"
    assert {p["Name"]: p["DisplayName"] for p in node["Ports"]["$values"]}["In"] == "In"
    assert str(node["Id"]) in nodes(doc)


# -- Gaea 2 node types in specs ------------------------------------------------------------------------


def color_library(folder: Path) -> Path:
    folder.mkdir()
    guide = {"Libraries": {"Rock": {"176": "guid-rock-176"}, "Green": {"18": "guid-green-18"}}}
    gradients = {"Gradients": [{"Id": "guid-other"}, {"Id": "guid-green-18"}, {"Id": "guid-rock-176"}]}
    (folder / g3compat.LEGACY_GUIDE).write_text(json.dumps(guide), encoding="utf-8")
    (folder / g3compat.GRADIENTS).write_text(json.dumps(gradients), encoding="utf-8")
    return folder


def test_retired_gaea2_nodes_are_rewritten(tmp_path: Path) -> None:
    colors = color_library(tmp_path / "Color")
    spec = {
        "nodes": [
            {"id": "a", "type": "Autolevel"},
            {"id": "s", "type": "SatMap", "params": {"Library": "Green", "LibraryItem": 18, "Reverse": True}},
            {"id": "r", "type": "SatMap", "params": {"LibraryItem": 176}},
            {"id": "f", "type": "File", "params": {"FileName": "C:/h.png", "Gamma": 2}},
            {"id": "d", "type": "DuneSea", "params": {"Height": 0.4, "DuneType": "B"}},
            {"id": "m", "type": "Mountain", "params": {"Style": "Old", "ReduceDetails": True}},
        ]
    }
    known = {"Mountain": template("Mountain", params=("Style", "Seed"))}
    out, notes = g3compat.rewrite_spec(spec, known, colors)
    by_id = {n["id"]: n for n in out["nodes"]}
    assert by_id["a"] == {"id": "a", "type": "Adjust", "params": {"Autolevel": True}}
    assert by_id["s"]["type"] == "Colorize"
    assert by_id["s"]["params"] == {
        "Mode": "SatMaps",
        "Reverse": True,
        "CLUT": "guid-green-18",
        "LibraryItem": 1,
    }
    assert by_id["r"]["params"]["CLUT"] == "guid-rock-176"  # Gaea 2's default library is Rock
    assert by_id["f"]["params"] == {"RelativePath": False, "Filename": "C:/h.png"}
    assert by_id["d"]["type"] == "Sand" and by_id["d"]["params"]["Height"] == 0.4
    assert by_id["m"]["params"] == {"Style": "Old"}
    assert any("dropped Gamma" in n for n in notes)
    assert any("DuneType" in n for n in notes) and any("ReduceDetails" in n for n in notes)
    assert spec["nodes"][0]["type"] == "Autolevel"  # the input is not changed


def test_a_type_the_templates_know_is_kept() -> None:
    spec = {"nodes": [{"id": "a", "type": "Autolevel"}]}
    out, notes = g3compat.rewrite_spec(spec, {"Autolevel": template("Autolevel")})
    assert out["nodes"][0]["type"] == "Autolevel" and notes == []


def test_satmap_without_colour_library_says_so() -> None:
    out, notes = g3compat.rewrite_spec(
        {"nodes": [{"id": "c", "type": "SatMap", "params": {"LibraryItem": 9}}]}, {}
    )
    assert "CLUT" not in out["nodes"][0]["params"]
    assert "no Gaea 3 gradient" in notes[0]
    assert g3compat.replacement("LinearGradient") == "Gradient"


# -- node classes (data/g3_node_schema.json) -----------------------------------------------------------


def catalog(**params: list[tuple[str, str]]) -> Catalog:
    made = {
        name: SimpleNamespace(params=[SimpleNamespace(name=gui, type=kind, enum=()) for gui, kind in items])
        for name, items in params.items()
    }
    return SimpleNamespace(nodes=made)


def test_shipped_schema_covers_gaea3() -> None:
    schema = setup.load_g3_schema()
    assert schema is not None and len(schema["nodes"]) >= 176
    dunes = schema["nodes"]["Dunes"]
    assert dunes["json_type"] == "QuadSpinner.Gaea.Nodes.Dunes, Gaea.Nodes"
    assert ["SandIn", "In", "SandIn"] in dunes["ports"]
    assert schema["nodes"]["Mountain"]["params"]["Style"]["enum"] == [
        "Basic",
        "Eroded",
        "Old",
        "Alpine",
        "Strata",
    ]


def test_schema_confirms_keys_trims_baseline_nodes_and_makes_templates() -> None:
    schema = {
        "gaea_version": "3.0.0.3000",
        "nodes": {
            "Mountain": {
                "json_type": "M",
                "params": {"Style": {"type": "MountainStyle", "enum": ["Old"]}, "Height": {"type": "Single"}},
                "ports": [["In", "PrimaryIn", "In"], ["Out", "PrimaryOut", "Out"]],
            },
            "Terraces": {
                "json_type": "T",
                "params": {"Spacing": {"type": "Single"}},
                "ports": [["In", "PrimaryIn, Required", "In"], ["Out", "PrimaryOut", "Out"]],
            },
            "Dunes": {
                "json_type": "D",
                "version": None,
                "params": {"Amount": {"type": "Single", "default": 0.01}, "Duration": {"type": "Single"}},
                "ports": [["In", "PrimaryIn, Required", "Base"], ["Out", "PrimaryOut", "Out"]],
            },
        },
    }
    data = {
        "nodes": {
            "Mountain": {"params": {"Height": {"json": "float", "gui": "Height"}}, "ports": []},
            "Terraces": {
                "params": {"Spacing": {"json": "float"}, "Modulation": {"json": "float"}},
                "ports": [["In", "PrimaryIn"], ["Out", "PrimaryOut"], ["Modulation", "In"]],
                "from": "baseline-g2",
            },
        },
        "meta": {},
    }
    unmapped = {"gui_without_key": {"Mountain": {"Style": "Style"}}, "coverage": {}}
    cat = catalog(
        Mountain=[("Style", "enum"), ("Height", "float")],
        Terraces=[("Spacing", "float")],
        Dunes=[("Sand Amount", "float"), ("Duration", "float")],
    )
    setup.apply_g3_schema(data, unmapped, schema, cat, make={"Dunes"})
    mountain = data["nodes"]["Mountain"]
    assert list(mountain["params"]) == ["Style", "Height"]  # the class order
    assert mountain["params"]["Style"]["proof"] == "schema"
    assert "Mountain" not in unmapped["gui_without_key"]
    terraces = data["nodes"]["Terraces"]
    assert "Modulation" not in terraces["params"]
    assert terraces["ports"] == [["In", "PrimaryIn, Required"], ["Out", "PrimaryOut"]]
    dunes = data["nodes"]["Dunes"]
    assert dunes["from"] == "schema" and dunes["type"] == "D"
    assert dunes["params"]["Amount"]["gui"] == "Sand Amount" and dunes["params"]["Amount"]["sample"] == 0.01
    assert dunes["port_display"] == {"In": "Base"}
    assert data["meta"]["schema"]["node_types_made"] == 1


# -- export formats ------------------------------------------------------------------------------------


def test_png_names_follow_gaea3(g3_cfg: config_module.Config, cfg) -> None:
    g3_doc, g2_doc = new_terrain(g3_cfg), new_terrain(cfg)
    assert formats.stored(g3_doc, "PNG16") == "PNG64"  # 16 bits per channel
    assert formats.stored(g3_doc, "PNG8") == "PNG16"  # 8-bit RGB, not a palette
    assert formats.stored(g3_doc, "EXR") == "EXR"
    assert formats.stored(g2_doc, "PNG16") == "PNG16"
    assert formats.name("PNG64", gaea3=True) == "PNG16"
    assert formats.name("PNG16", gaea3=False) == "PNG16"


# -- Swarm 3 --------------------------------------------------------------------------------------------


def test_report_and_console_are_read(tmp_path: Path) -> None:
    (tmp_path / swarm.REPORT_FILE).write_text(
        "Result: Success\nResolution: 512\n101: Mountain - 00:00:01.60\n102: Erosion2 - 00:00:02.10\n"
        "Node failure events: 0\nExport completion events: 2\n",
        encoding="utf-8",
    )
    report = swarm.read_report(tmp_path)
    assert report == {
        "nodes": {"101": "Mountain", "102": "Erosion2"},
        "node_ms": {"101": 1600.0, "102": 2100.0},
        "result": "Success",
        "node_failures": 0,
        "exports": 2,
    }
    console = "\n".join(
        [
            "Gaea Build Swarm 3.0.0.3000",
            "Building Mountain...",
            "Exporting Mountain - Height_Out.png...",
            "Build completed.",
        ]
    )
    parsed = swarm.parse_log(console)
    assert "Mountain" in parsed["nodes_built"]
    assert parsed["exports"][0]["file"] == "Height_Out.png"
    assert parsed["errors"] == []


def test_gaea3_build_writes_a_copy_that_points_at_the_build_folder(tmp_path: Path, g3_cfg) -> None:
    from gaea_mcp.core.serializer import dumps

    terrain = tmp_path / "t.terrain"
    terrain.write_text(dumps(new_terrain(g3_cfg)), encoding="utf-8")
    copy = swarm.build_copy(terrain, tmp_path / "build")
    written = json.loads(copy.read_text(encoding="utf-8"))
    assert bd.get(bd.definition(written), "Destination") == str(tmp_path / "build")
    assert copy.parent == tmp_path / "build"


def test_gaea3_tiled_settings_keep_one_bucket(cfg, g3_cfg, tmp_path: Path) -> None:
    from gaea_mcp.core import features as ft
    from gaea_mcp.core.errors import GaeaError
    from gaea_mcp.core.sandbox import today_dir
    from gaea_mcp.core.serializer import read_terrain, write_terrain
    from gaea_mcp.tools.settings import edit_settings

    box = today_dir(cfg)
    src = write_terrain(new_terrain(g3_cfg), box / "canyon_tiled_g3_v001.terrain", cfg=cfg)
    out = edit_settings("set_build", str(src), resolution=16384, tiles=8, tiled=True)
    assert "16384 px, 8 tiles of 2048" in out and ", tiled" in out
    doc = read_terrain(box / "canyon_tiled_g3_v002.terrain")
    build = bd.definition(doc)
    assert build["Mode"] == {"Type": "Standard"}  # Hybrid repeats the terrain in every bucket
    assert build["Output"]["Type"] == "CroppedTiles"
    assert build["Sizing"]["BucketResolution"] == build["Sizing"]["Resolution"] == 16384
    with pytest.raises(GaeaError, match="32768"):
        ft.set_resolution(doc, 32768)

    # a file saved as Hybrid in Gaea is built as Standard; its own copy is not changed
    bd.put(build, Type="Hybrid", HybridSubdivision="Balanced", BucketResolution=2048)
    saved = write_terrain(doc, box / "hybrid_g3_v001.terrain", cfg=cfg)
    copied = bd.definition(read_terrain(swarm.build_copy(saved, tmp_path / "b", resolution=1024)))
    assert copied["Mode"]["Type"] == "Standard"
    assert copied["Sizing"]["BucketResolution"] == copied["Sizing"]["Resolution"] == 1024
    assert copied["Tiles"]["CountPerAxis"] == 4 and copied["Tiles"]["Resolution"] == 256
    assert bd.get(bd.definition(read_terrain(saved)), "Type") == "Hybrid"

    single = edit_settings("set_build", str(box / "canyon_tiled_g3_v002.terrain"), tiled=False)
    assert ", tiled" not in single


def test_gaea3_build_copy_populates_region_scope_and_filters_artifacts(tmp_path: Path, g3_cfg) -> None:
    from gaea_mcp.core import features as ft
    from gaea_mcp.core.serializer import read_terrain, write_terrain

    doc = new_terrain(g3_cfg)
    ft.set_resolution(doc, 4096)
    ft.add_region(doc, "hero_n", (0.2, 0.5, 0.9), size=2048, width=0.25, x=0.375, y=0.75)
    src = write_terrain(doc, tmp_path / "reg.terrain", cfg=g3_cfg)

    bdir = tmp_path / "build"
    copy_path = swarm.build_copy(src, bdir, region="hero_n")
    copied = read_terrain(copy_path)
    bdef = bd.definition(copied)
    assert bdef["Mode"]["Type"] == "Region"
    assert bdef["Scope"]["Portion"]["Name"] == "hero_n"
    assert bdef["Scope"]["Position"] == {"X": 0.375, "Y": 0.75}
    assert bdef["Sizing"]["Resolution"] == 2048
    assert bdef["Sizing"]["BucketResolution"] == 2048

    (bdir / ".BuildArtifacts").mkdir(parents=True, exist_ok=True)
    (bdir / ".BuildArtifacts" / "101_Mountain_Out_y0_x0.graw").write_bytes(b"cache")
    tile_exr = bdir / "height_Out_y0_x0.exr"
    tile_exr.write_bytes(b"exr")
    assert swarm.list_outputs(bdir) == [tile_exr]
    assert housekeeping.build_files(bdir) == [tile_exr]
    assert swarm.clean_build_artifacts(bdir, preserve=True) == 0
    assert (bdir / ".BuildArtifacts").is_dir()
    assert swarm.clean_build_artifacts(bdir, preserve=False) == 5
    assert not (bdir / ".BuildArtifacts").exists()
    assert tile_exr.is_file()


def test_gaea3_job_cleans_build_artifacts_unless_preserved(
    tmp_path: Path, g3_cfg, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from gaea_mcp.core import features as ft
    from gaea_mcp.core.serializer import write_terrain

    for keep in (False, True):
        doc = new_terrain(g3_cfg)
        ft.set_tiled(doc, True)
        ft.set_resolution(doc, 2048)
        ft.set_tiles(doc, 2)
        bd.put(bd.definition(doc), PreserveTiledCache=keep)
        t_path = write_terrain(doc, tmp_path / f"t_{keep}.terrain", cfg=g3_cfg)
        bdir = tmp_path / f"out_{keep}"
        code = (
            f"from pathlib import Path; b = Path({str(bdir)!r}); "
            "(b / '.BuildArtifacts').mkdir(parents=True, exist_ok=True); "
            "(b / '.BuildArtifacts' / '101_Out_y0_x0.graw').write_bytes(b'1234567'); "
            "(b / 'height_Out_y0_x0.exr').write_bytes(b'exr'); "
            "(b / 'report.txt').write_text('Result: Success\\nNode failure events: 0\\n')"
        )
        monkeypatch.setattr(swarm, "swarm_command", lambda *a, _c=code, **k: [sys.executable, "-c", _c])
        mgr = swarm.JobManager(g3_cfg)
        job = swarm.Job(id=f"j-{keep}", terrain=str(t_path), buildpath=str(bdir), timeout_s=20)
        mgr.wait(mgr.submit(job), 20)
        assert job.state == "done", job.message
        assert (bdir / ".BuildArtifacts").exists() is keep
        assert [Path(p).name for p in job.outputs] == ["height_Out_y0_x0.exr"]


def test_schema_syncs_legacy_example_ports_without_clobbering_mixer() -> None:
    schema = {
        "gaea_version": "3.0.0.3000",
        "nodes": {
            "Thermal": {
                "json_type": "QuadSpinner.Gaea.Nodes.Thermal, Gaea.Nodes",
                "params": {},
                "ports": [
                    ["In", "PrimaryIn, Required", "In"],
                    ["Out", "PrimaryOut", "Out"],
                    ["Deposits", "Out", "Loose"],
                    ["DebrisHash", "Out", "DebrisHash"],
                ],
            },
            "Mixer": {
                "json_type": "QuadSpinner.Gaea.Nodes.Mixer, Gaea.Nodes",
                "params": {},
                "ports": [
                    ["In", "PrimaryIn, Required", "In"],
                    ["Out", "PrimaryOut", "Out"],
                    ["Layer1", "In", "Layer1"],
                    ["Mask1", "In", "Mask1"],
                ],
            },
        },
    }
    data = {
        "nodes": {
            "Thermal": {
                "params": {},
                "ports": [["In", "PrimaryIn, Required"], ["Out", "PrimaryOut"], ["Deposits", "Out"]],
            },
            "Mixer": {
                "params": {},
                "ports": [
                    ["In", "PrimaryIn, Required"],
                    ["Out", "PrimaryOut"],
                    ["Layer1", "In"],
                    ["Mask1", "In"],
                    ["Layer2", "In"],
                    ["Mask2", "In"],
                ],
            },
        },
        "meta": {},
    }
    unmapped = {"gui_without_key": {}, "coverage": {}}
    setup.apply_g3_schema(data, unmapped, schema, catalog())
    assert ["DebrisHash", "Out"] in data["nodes"]["Thermal"]["ports"]
    assert data["nodes"]["Thermal"]["port_display"] == {"Deposits": "Loose"}
    assert ["Layer2", "In"] in data["nodes"]["Mixer"]["ports"]


def test_mixer_combine_alternative_and_effect_verifier(tmp_path: Path, g3_cfg) -> None:
    import numpy as np
    from PIL import Image

    from gaea_mcp.core import catalog as cat
    from gaea_mcp.core import graph as g
    from gaea_mcp.core import mixer, validator
    from gaea_mcp.core.errors import GaeaError
    from gaea_mcp.core.templates import get_templates
    from gaea_mcp.tools.catalog import _node_json

    tpls = get_templates()
    # Non-destructive Combine chain (1 layer and multi-layer)
    with pytest.raises(GaeaError):
        mixer.combine_color_chain("c1", [])
    with pytest.raises(GaeaError):
        mixer.combine_color_chain("c1", [{"mask_id": "m"}])
    for bad_layer in (
        {"layer_id": "c2", "mode": "NotAMode"},
        {"layer_id": "c2", "blending": float("nan")},
        {"layer_id": "c2", "blending": "half"},
        {"layer_id": "c2", "blending": 1.5},
        {"layer_id": "c2", "blending": True},
    ):
        with pytest.raises(GaeaError) as exc_info:
            mixer.combine_color_chain("c1", [bad_layer])
        assert exc_info.value.code == "bad_mixer_layers"

    chain = mixer.combine_color_chain(
        "c1",
        [
            {"layer_id": "c2", "mask_id": "m", "blending": 0.8},
            {"layer_id": "c3", "blending": 0.5, "mode": "Multiply"},
        ],
    )
    assert len(chain["nodes"]) == 2
    assert chain["output_node"] == "color_blend_2"

    src_type = "Colorize" if "Colorize" in tpls.nodes else "SatMap"
    spec = {
        "name": "combine_chain_test",
        "nodes": [
            {"id": "m", "type": "Mountain", "params": {"Seed": 1}},
            {"id": "c1", "type": src_type},
            {"id": "c2", "type": src_type},
            {"id": "c3", "type": src_type},
            *chain["nodes"],
        ],
        "edges": [
            {"from": "m", "to": "c1"},
            {"from": "m", "to": "c2"},
            {"from": "m", "to": "c3"},
            *chain["edges"],
        ],
        "exports": [{"node": chain["output_node"], "filename": "Out", "format": "PNG8"}],
    }
    doc = g.from_spec(spec, tpls, g3_cfg)
    issues = validator.validate(doc, g3_cfg, tpls, for_build=True)
    assert not [i for i in issues if i.level == "error"], issues

    # Verify pixel-diff helper on identical vs changed RGB images
    base_p = tmp_path / "base.png"
    same_p = tmp_path / "same.png"
    diff_p = tmp_path / "diff.png"
    Image.fromarray(np.full((32, 32, 3), [220, 40, 40], dtype=np.uint8)).save(base_p)
    Image.fromarray(np.full((32, 32, 3), [220, 40, 40], dtype=np.uint8)).save(same_p)
    Image.fromarray(np.full((32, 32, 3), [40, 40, 220], dtype=np.uint8)).save(diff_p)

    same_res = mixer.verify_mixer_effect(base_p, same_p)
    diff_res = mixer.verify_mixer_effect(base_p, diff_p)
    assert same_res["effective"] is False and same_res["changed_pct"] == 0.0
    assert diff_res["effective"] is True and diff_res["changed_pct"] == 100.0

    # Validator emits mixer_swarm recommending Combine
    mx_doc = new_terrain(g3_cfg)
    mx = add_node(mx_doc, template("Mixer"))
    g.mark_export(mx_doc, mx["Id"], template("Mixer"), "mx", "PNG8")
    mx_issues = [i for i in validator.validate(mx_doc, g3_cfg, tpls) if i.code == "mixer_swarm"]
    assert mx_issues and "Combine" in mx_issues[0].fix

    nodes_cat = cat.get_catalog().nodes
    if "Mixer" in nodes_cat:
        assert "swarm_note" in _node_json(nodes_cat["Mixer"])


def test_catalog_verifiable_coverage_matrix_and_unmapped_qualification() -> None:
    from gaea_mcp.core import catalog as cat
    from gaea_mcp.core import coverage
    from gaea_mcp.core.templates import get_templates
    from gaea_mcp.tools.catalog import _coverage

    assert coverage.qualify_unmapped_param("Mesher", "Create UVs")["category"] == "legacy_doc_label"
    assert coverage.qualify_unmapped_param("Mesher", "Create UVs")["replaced_by"] == "UVMode"
    assert coverage.qualify_unmapped_param("MathX", "Open Editor")["category"] == "ui_command"
    assert coverage.qualify_unmapped_param("Trees", "Preview Info")["category"] == "ui_readonly"
    assert coverage.qualify_unmapped_param("Mountain", "NonExistent")["category"] == "unknown"

    c = cat.get_catalog()
    tpls = get_templates()
    report = coverage.build_coverage_report(c, tpls, gaea_major=3)
    by_name = {e["name"]: e for e in report["nodes"]}
    if "Mixer" in by_name:
        assert by_name["Mixer"]["measured_effect"] == "known_swarm_noop"
    for en in ("CutNoise", "FileSequence", "Pond", "SpectralEmbedder"):
        if en in by_name and not by_name[en]["has_template"]:
            assert by_name[en]["build_status"] == "unregistered_in_swarm"
            assert by_name[en]["measured_effect"] == "unavailable"

    # Deterministic synthetic catalog tests all 3 coverage fixes even without a live Nodes.json.
    from gaea_mcp.core.catalog import Catalog, Node
    from gaea_mcp.core.templates import NodeTemplate, Templates

    def _syn_tpl(name: str, instances: int) -> NodeTemplate:
        return NodeTemplate(
            name=name,
            json_type=f"QuadSpinner.Gaea.Nodes.{name}, Gaea.Nodes",
            version=None,
            key_order=(),
            param_keys=(),
            ports=(("Out", "PrimaryOut"),),
            instances=instances,
            params={},
            lookup={},
            port_names=frozenset({"Out"}),
        )

    syn_cat = Catalog(
        nodes={
            n: Node(name=n, description="", params=())
            for n in ("Mountain", "Slope", "Mixer", "CutNoise")
        },
        examples_dir=Path("."),
    )
    syn_tpls = Templates(
        nodes={
            "Mountain": _syn_tpl("Mountain", 3),
            "Slope": _syn_tpl("Slope", 2),
            "Mixer": _syn_tpl("Mixer", 1),
        },
        modifiers={},
        node_tail=(),
        port_keys=(),
        meta={},
    )

    synthetic = coverage.build_coverage_report(
        syn_cat, syn_tpls, g3_check={"nodes": {"Mountain": "ok"}, "schema_nodes": {}}, gaea_major=3
    )
    syn_by_name = {e["name"]: e for e in synthetic["nodes"]}
    assert synthetic["summary"]["build_verified"] == 1
    assert synthetic["summary"]["seen_in_example"] == 2
    assert syn_by_name["Mountain"]["build_status"] == "ok"
    assert syn_by_name["Mountain"]["measured_effect"] == "untested"
    assert syn_by_name["Slope"]["build_status"] == "seen_in_example"
    assert syn_by_name["Slope"]["measured_effect"] == "untested"
    assert syn_by_name["Mixer"]["build_status"] == "seen_in_example"
    assert syn_by_name["Mixer"]["measured_effect"] == "known_swarm_noop"
    assert syn_by_name["CutNoise"]["build_status"] == "unregistered_in_swarm"
    assert syn_by_name["CutNoise"]["measured_effect"] == "unavailable"

    # g3_baseline_check.json must only apply on Gaea 3+.
    g2_report = coverage.build_coverage_report(
        syn_cat, syn_tpls, g3_check={"nodes": {"Mountain": "ok"}, "schema_nodes": {}}, gaea_major=2
    )
    g2_by_name = {e["name"]: e for e in g2_report["nodes"]}
    assert g2_report["summary"]["build_verified"] == 0
    assert g2_report["summary"]["seen_in_example"] == 3
    assert g2_by_name["Mountain"]["build_status"] == "seen_in_example"
    assert g2_by_name["Mixer"]["measured_effect"] == "untested"
    assert g2_by_name["CutNoise"]["build_status"] == "missing_template"
    assert g2_by_name["CutNoise"]["measured_effect"] == "untested"

    lines = _coverage(c, tpls, None, None, detail=False)
    assert 1 <= len(lines) <= 15
    assert "coverage:" in lines[0] and "seen-in-example" in lines[0] and "params:" in lines[1]

    raw_json = _coverage(c, tpls, "Mixer", None, detail=True)
    parsed = json.loads(raw_json[0])
    assert "summary" in parsed and "nodes" in parsed


def test_graph_combine_colors_action(cfg, g3_cfg) -> None:
    from gaea_mcp.core import graph as g
    from gaea_mcp.core import validator
    from gaea_mcp.core.errors import GaeaError
    from gaea_mcp.core.sandbox import today_dir
    from gaea_mcp.core.serializer import read_terrain, write_terrain
    from gaea_mcp.core.templates import get_templates
    from gaea_mcp.tools.graph import edit_graph

    tpls = get_templates()
    src_type = "Colorize" if "Colorize" in tpls.nodes else "SatMap"
    doc = g.from_spec(
        {
            "name": "combine_tool_test",
            "nodes": [
                {"id": "m", "type": "Mountain", "params": {"Seed": 7}},
                {"id": "c1", "type": src_type, "name": "BaseCol"},
                {"id": "c2", "type": src_type, "name": "LayerCol"},
                {"id": "c3", "type": src_type, "name": "TopCol"},
                {"id": "mask", "type": "Slope", "name": "SlopeMask"},
                {"id": "out", "type": "Adjust", "name": "FinalOut"},
            ],
            "edges": [
                {"from": "m", "to": "c1"},
                {"from": "m", "to": "c2"},
                {"from": "m", "to": "c3"},
                {"from": "m", "to": "mask"},
            ],
            "exports": [{"node": "out", "filename": "Final", "format": "PNG8"}],
        },
        tpls,
        g3_cfg,
    )
    box = today_dir(cfg)
    src = write_terrain(doc, box / "combine_tool_v001.terrain", cfg=cfg)

    with pytest.raises(GaeaError) as exc_missing:
        edit_graph("combine_colors", str(src), node="BaseCol", params={})
    assert exc_missing.value.code == "bad_mixer_layers"

    with pytest.raises(GaeaError) as exc_unknown:
        edit_graph(
            "combine_colors",
            str(src),
            node="BaseCol",
            params={"layers": [{"layer_id": "NoSuchNode"}]},
        )
    assert exc_unknown.value.code == "unknown_node_ref"

    # Original file remains untouched on error.
    assert len(nodes(read_terrain(src))) == 6

    out = edit_graph(
        "combine_colors",
        str(src),
        node="BaseCol",
        to="FinalOut",
        name="RockBlend",
        params={
            "layers": [
                {"layer_id": "LayerCol", "mask_id": "SlopeMask", "blending": 0.75},
                {"layer_id": "TopCol", "blending": 0.4, "mode": "Multiply"},
            ]
        },
    )
    assert "chained 2 Combine node(s): " in out and "RockBlend_1" in out and "RockBlend_2" in out
    assert "->" in out

    v2_path = box / "combine_tool_v002.terrain"
    v2 = read_terrain(v2_path)
    issues = validator.validate(v2, g3_cfg, tpls, for_build=True)
    assert not [i for i in issues if i.level == "error"], issues
    combines = [n for n in nodes(v2).values() if n.get("Name", "").startswith("RockBlend_")]
    assert len(combines) == 2


def test_v30_gui_feasibility_audit_report_and_tool(tmp_path: Path, g3_cfg) -> None:
    import asyncio

    from mcp.client.client import Client

    from gaea_mcp.core import gui_audit
    from gaea_mcp.server import mcp

    # Present binaries report supported_via_cli / supported_via_swarm / present_not_probed.
    fake_dir = tmp_path / "gaea3"
    fake_dir.mkdir()
    for name in gui_audit.INSPECTED_BINARIES:
        (fake_dir / name).write_bytes(b"x")
    present_cfg = config_module.Config(**{**g3_cfg.__dict__, "gaea_path": fake_dir})
    present = gui_audit.audit_gui_interfaces(present_cfg)
    assert present["missing_binaries"] == []
    assert present["capabilities"]["open_terrain_in_gui"]["status"] == "supported_via_cli"
    assert present["capabilities"]["read_active_document"]["status"] == "partial_window_title_only"
    assert present["capabilities"]["warm_swarmhost_worker"]["status"] == "present_not_probed"
    assert present["capabilities"]["headless_swarm_operations"]["status"] == "supported_via_swarm"
    present_lines = gui_audit.format_gui_audit(present)
    assert 1 <= len(present_lines) <= 15
    assert "binaries: all 5 present" in present_lines[1]

    # Missing binaries report missing_binary in both JSON report and formatted text.
    missing_cfg = config_module.Config(**{**g3_cfg.__dict__, "gaea_path": tmp_path / "missing"})
    missing = gui_audit.audit_gui_interfaces(missing_cfg)
    assert set(missing["missing_binaries"]) == set(gui_audit.INSPECTED_BINARIES)
    assert missing["capabilities"]["open_terrain_in_gui"]["status"] == "missing_binary"
    assert missing["capabilities"]["warm_swarmhost_worker"]["status"] == "missing_binary"
    assert missing["capabilities"]["headless_swarm_operations"]["status"] == "missing_binary"
    missing_lines = gui_audit.format_gui_audit(missing)
    assert 1 <= len(missing_lines) <= 15
    assert "binaries: missing" in missing_lines[1] and "Gaea.Swarm.exe" in missing_lines[1]

    async def _call() -> str:
        async with Client(mcp) as client:
            return (await client.call_tool("gaea", {"action": "gui_audit"})).content[0].text

    reply = asyncio.run(_call())
    assert "v3.0 GUI feasibility audit" in reply
    assert len(reply.splitlines()) <= 15


def _synthetic_archetype(kind: str, seed: int, size: int = 128) -> np.ndarray:
    """Generate 10 distinct procedural terrain archetypes with seed-dependent layout."""
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:size, 0:size].astype(np.float64) / float(size - 1)

    def _fbm(octaves: int, base_freq: float, persistence: float = 0.5) -> np.ndarray:
        out = np.zeros((size, size), dtype=np.float64)
        amp = 1.0
        freq = base_freq
        for _ in range(octaves):
            ang = rng.uniform(0.0, 2.0 * np.pi)
            ph1 = rng.uniform(0.0, 2.0 * np.pi)
            ph2 = rng.uniform(0.0, 2.0 * np.pi)
            u = xx * np.cos(ang) + yy * np.sin(ang)
            v = -xx * np.sin(ang) + yy * np.cos(ang)
            out += amp * (np.sin(2.0 * np.pi * freq * u + ph1) * np.cos(2.0 * np.pi * freq * v + ph2))
            freq *= 2.03
            amp *= persistence
        return out

    if kind == "alpine_peaks":
        # Sharp ridged peaks with high relief and steep slopes.
        h = np.clip(1.0 - np.abs(_fbm(5, 2.5, 0.55)), 0.0, 1.0) ** 2.2
    elif kind == "rolling_hills":
        # Smooth, low-frequency gentle undulations.
        h = 0.35 + 0.18 * _fbm(2, 1.5, 0.4)
    elif kind == "narrow_canyon":
        # High flat plateau incised by a deep narrow slot canyon.
        cx = rng.uniform(0.35, 0.65)
        wiggle = 0.04 * np.sin(2.0 * np.pi * yy * 2.0 + rng.uniform(0, 6.28))
        dist = np.abs(xx - (cx + wiggle))
        h = 0.85 - 0.78 * np.exp(-((dist / 0.06) ** 2)) + 0.02 * _fbm(3, 4.0, 0.45)
    elif kind == "volcano_cone":
        # Single conical peak with a sunken caldera at the summit.
        cx, cy = rng.uniform(0.35, 0.65), rng.uniform(0.35, 0.65)
        r = np.hypot(xx - cx, yy - cy)
        cone = np.clip(1.0 - r * 2.2, 0.0, 1.0) ** 1.3
        caldera = 0.35 * np.exp(-((r / 0.08) ** 2))
        h = cone - caldera + 0.02 * _fbm(3, 5.0, 0.4)
    elif kind == "flat_mesa":
        # Broad flat top + flat desert floor separated by steep cliff escarpment.
        cx, cy = rng.uniform(0.4, 0.6), rng.uniform(0.4, 0.6)
        r = np.hypot(xx - cx, yy - cy) + 0.04 * _fbm(2, 3.0, 0.5)
        h = 0.1 + 0.75 / (1.0 + np.exp((r - 0.28) * 38.0))
    elif kind == "linear_dunes":
        # Strongly anisotropic parallel sand-dune wave trains.
        ang = rng.uniform(0.0, np.pi)
        u = xx * np.cos(ang) + yy * np.sin(ang)
        ph = rng.uniform(0.0, 2.0 * np.pi)
        wave = np.sin(2.0 * np.pi * 9.0 * u + ph)
        h = 0.25 + 0.12 * (0.6 * wave + 0.4 * np.abs(wave))
    elif kind == "crater_field":
        # Flat plain punctuated by circular impact craters with raised rims.
        h = np.full((size, size), 0.45, dtype=np.float64) + 0.015 * _fbm(2, 4.0, 0.4)
        for _ in range(7):
            cx, cy = rng.uniform(0.15, 0.85), rng.uniform(0.15, 0.85)
            rad = rng.uniform(0.07, 0.12)
            r = np.hypot(xx - cx, yy - cy) / rad
            bowl = -0.25 * np.clip(1.0 - r * r, 0.0, 1.0)
            rim = 0.10 * np.exp(-(((r - 1.0) / 0.22) ** 2))
            h += bowl + rim
    elif kind == "terraced_steps":
        # Quantized horizontal elevation benches.
        ramp = 0.6 * xx + 0.4 * yy + 0.15 * _fbm(2, 1.5, 0.5)
        ramp = (ramp - ramp.min()) / max(ramp.max() - ramp.min(), 1e-6)
        h = np.floor(ramp * 6.0) / 6.0 + 0.01 * _fbm(2, 6.0, 0.4)
    elif kind == "coastal_slope":
        # Large flat submerged shelf rising into a gentle coastal landmass.
        ang = rng.uniform(0.0, 2.0 * np.pi)
        shore = (xx - 0.5) * np.cos(ang) + (yy - 0.5) * np.sin(ang) + 0.08 * _fbm(2, 2.0, 0.5)
        h = np.clip(shore * 1.4, 0.0, 1.0) ** 1.1
    else:  # rough_badlands
        # High-frequency jagged eroded gullies across the whole tile.
        h = 0.5 + 0.22 * _fbm(6, 7.0, 0.72)

    h = np.clip(h, 0.0, 1.0)
    return h.astype(np.float32)


def test_terrain_similarity_descriptors_invariance_and_10_archetype_benchmark() -> None:
    from gaea_mcp.core import similarity
    from gaea_mcp.core.errors import GaeaError
    from gaea_mcp.core.scale import TerrainScale

    scale = TerrainScale(5000.0, 1200.0)
    base = _synthetic_archetype("alpine_peaks", seed=101)
    fp_base = similarity.compute_fingerprint(base, scale)

    # Identical heightmap scores exact 1.0.
    same = similarity.compare_fingerprints(fp_base, fp_base)
    assert same["score"] == 1.0 and same["same_scale"] and same["same_resolution"] and not same["warnings"]

    # 90-degree rotation + circular shift remains highly similar.
    transformed = np.roll(np.rot90(base), shift=(21, -17), axis=(0, 1))
    rot_cmp = similarity.compare_fingerprints(fp_base, similarity.compute_fingerprint(transformed, scale))
    assert rot_cmp["score"] >= 0.85, rot_cmp

    # Scale and resolution mismatches emit explicit warnings.
    small = base[::2, ::2]
    diff_scale = similarity.compare_fingerprints(
        fp_base, similarity.compute_fingerprint(small, TerrainScale(10000.0, 2500.0))
    )
    assert not diff_scale["same_scale"] and not diff_scale["same_resolution"]
    assert len(diff_scale["warnings"]) == 2

    # Invalid inputs raise bad_heightmap / unnormalized_heightmap.
    with pytest.raises(GaeaError) as bad_dim:
        similarity.compute_fingerprint(np.zeros((32, 32, 3), dtype=np.float32), scale)
    assert bad_dim.value.code == "bad_heightmap"
    bad_nan = base.copy()
    bad_nan[0, 0] = np.nan
    with pytest.raises(GaeaError) as bad_val:
        similarity.compute_fingerprint(bad_nan, scale)
    assert bad_val.value.code == "bad_heightmap"
    with pytest.raises(GaeaError) as raw_m:
        similarity.compute_fingerprint(np.linspace(300.0, 1500.0, 64 * 64).reshape(64, 64), scale)
    assert raw_m.value.code == "unnormalized_heightmap"

    # Non-square 2:1 45-degree plane keeps identical slope distribution to a square 45-degree plane.
    yy_sq, _ = np.mgrid[0:64, 0:64].astype(np.float32)
    yy_ns, _ = np.mgrid[0:64, 0:128].astype(np.float32)
    sq_plane = yy_sq / 63.0
    ns_plane = yy_ns / 63.0  # same dy/row -> same 45-deg slope with square pixels
    fp_sq = similarity.compute_fingerprint(sq_plane, TerrainScale(630.0, 630.0))
    fp_ns = similarity.compute_fingerprint(ns_plane, TerrainScale(1270.0, 630.0))
    ns_cmp = similarity.compare_fingerprints(fp_sq, fp_ns)
    assert ns_cmp["components"]["slope"] >= 0.99, ns_cmp

    # Inverted canyon (1 - canyon) separates cleanly from upright canyon via signed polarity.
    canyon = _synthetic_archetype("narrow_canyon", seed=11)
    canyon_inv = 1.0 - canyon
    inv_cmp = similarity.compare_fingerprints(
        similarity.compute_fingerprint(canyon, scale),
        similarity.compute_fingerprint(canyon_inv, scale),
    )
    assert inv_cmp["components"]["polarity"] < 0.5, inv_cmp
    assert inv_cmp["score"] < 0.92, inv_cmp

    # Roadmap v2.8 Step A criterion: correct archetype in top-3 for >= 8/10 synthetic references.
    archetypes = (
        "alpine_peaks",
        "rolling_hills",
        "narrow_canyon",
        "volcano_cone",
        "flat_mesa",
        "linear_dunes",
        "crater_field",
        "terraced_steps",
        "coastal_slope",
        "rough_badlands",
    )
    candidates = [(k, _synthetic_archetype(k, seed=200 + i), scale) for i, k in enumerate(archetypes)]
    top3_hits = 0
    for i, kind in enumerate(archetypes):
        ref = _synthetic_archetype(kind, seed=100 + i)
        ranked = similarity.rank_candidates((kind, ref, scale), candidates)
        top3_labels = [r["label"] for r in ranked[:3]]
        if kind in top3_labels:
            top3_hits += 1
    assert top3_hits >= 8, f"Expected >= 8/10 top-3 archetype matches, got {top3_hits}/10"


def test_preview_compare_similarity_mode(cfg, tmp_path: Path) -> None:
    from PIL import Image

    from gaea_mcp.tools.preview import make_preview

    def _save_png16(name: str, arr: np.ndarray) -> Path:
        p = tmp_path / f"{name}.png"
        Image.fromarray(np.round(np.clip(arr, 0.0, 1.0) * 65535.0).astype(np.uint16)).save(p)
        return p

    ref = _save_png16("ref_canyon", _synthetic_archetype("narrow_canyon", seed=11))
    good = _save_png16("cand_canyon", _synthetic_archetype("narrow_canyon", seed=29))
    bad = _save_png16("cand_dunes", _synthetic_archetype("linear_dunes", seed=37))

    raw = make_preview(
        "compare",
        file=str(ref),
        others=[str(bad), str(good)],
        mode="similarity",
        detail=True,
        width_m=5000.0,
        relief_m=1200.0,
    )
    parsed = json.loads(raw)
    assert len(parsed["rankings"]) == 2
    assert parsed["label"] == "ref_canyon.png"
    assert parsed["rankings"][0]["file"] == str(good)
    assert parsed["rankings"][0]["label"] == "cand_canyon.png"
    assert parsed["rankings"][1]["label"] == "cand_dunes.png"
    assert parsed["rankings"][0]["score"] > parsed["rankings"][1]["score"]

    res = make_preview(
        "compare",
        file=str(ref),
        others=[str(bad), str(good)],
        mode="similarity",
        detail=False,
        width_m=5000.0,
        relief_m=1200.0,
    )
    assert isinstance(res, list) and len(res) == 2
    assert "similarity to ref_canyon.png" in res[0]
    assert "#1 cand_canyon.png" in res[0] and "#2 cand_dunes.png" in res[0]
    assert "pol " in res[0]

    from gaea_mcp.core.errors import GaeaError

    with pytest.raises(GaeaError) as bad_mode:
        make_preview("image", file=str(ref), mode="similarity")
    assert bad_mode.value.code == "bad_mode"

    # Separate build folders with the same output filename must label by build name, not Height_Out.png.
    ref_dir = tmp_path / "build_ref"
    a_dir = tmp_path / "build_a"
    b_dir = tmp_path / "build_b"
    for d, kind, seed in (
        (ref_dir, "narrow_canyon", 11),
        (a_dir, "narrow_canyon", 29),
        (b_dir, "linear_dunes", 37),
    ):
        d.mkdir()
        arr = _synthetic_archetype(kind, seed=seed)
        Image.fromarray(np.round(np.clip(arr, 0.0, 1.0) * 65535.0).astype(np.uint16)).save(
            d / "Height_Out.png"
        )
    same_name_raw = make_preview(
        "compare",
        file=str(ref_dir / "Height_Out.png"),
        others=[str(b_dir / "Height_Out.png"), str(a_dir / "Height_Out.png")],
        mode="similarity",
        detail=True,
        width_m=5000.0,
        relief_m=1200.0,
    )
    sn = json.loads(same_name_raw)
    assert sn["label"] == "build_ref"
    assert sn["rankings"][0]["label"] == "build_a"
    assert sn["rankings"][1]["label"] == "build_b"
def test_native_macro_archive_validation_and_inspection(tmp_path: Path, g3_cfg) -> None:
    import zipfile

    from gaea_mcp.core import native_macro
    from gaea_mcp.tools.files import inspect_macro

    def _write_macro(path: Path, meta: dict, data: bytes = b"payload", extra: list[tuple[str, bytes]] = ()):
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("metadata.json", json.dumps(meta))
            if data is not None:
                zf.writestr("data.bin", data)
            for name, content in extra:
                zf.writestr(name, content)

    # Zip-slip archive is rejected.
    bad_zip = tmp_path / "zipslip.macro"
    _write_macro(
        bad_zip,
        {"Id": "m-bad", "Name": "Evil"},
        extra=[("../evil.bin", b"boom")],
    )
    bad_info = native_macro.validate_native_macro(bad_zip, g3_cfg)
    assert not bad_info["valid"]
    assert any("unsafe" in e for e in bad_info["errors"])

    # Missing data.bin and missing Id/Name are rejected.
    no_bin = tmp_path / "nobin.macro"
    with zipfile.ZipFile(no_bin, "w") as zf:
        zf.writestr("metadata.json", json.dumps({"Id": "m-nobin", "Name": "NoBin"}))
    assert not native_macro.validate_native_macro(no_bin, g3_cfg)["valid"]

    no_id = tmp_path / "noid.macro"
    _write_macro(no_id, {"Description": "missing id and name"})
    assert not native_macro.validate_native_macro(no_id, g3_cfg)["valid"]

    # Valid .macro with real MacroMetadata fields reports no fabricated ports/variables.
    macro_dir = g3_cfg.gaea_path / "Data" / "Macros"
    macro_dir.mkdir(parents=True, exist_ok=True)
    # A corrupt installed .macro whose metadata.json is a JSON list must not break inspecting others.
    bad_installed = macro_dir / "broken_list.macro"
    with zipfile.ZipFile(bad_installed, "w") as zf:
        zf.writestr("metadata.json", json.dumps(["not", "a", "dict"]))
        zf.writestr("data.bin", b"x")
    dep_path = macro_dir / "helper.macro"
    _write_macro(dep_path, {"Id": "macro-dep-1", "Name": "Helper", "Version": "1.0", "GaeaVersion": "3.0.0"})

    valid_path = tmp_path / "canyon.macro"
    _write_macro(
        valid_path,
        {
            "Id": "macro-canyon-001",
            "Name": "CanyonKit",
            "Author": "Test",
            "URL": "https://example.com",
            "Version": "1.2",
            "Source": "User",
            "GaeaVersion": "3.0.0.3000",
            "Description": "Test canyon macro",
            "SearchString": "canyon",
            "DependentMacros": ["macro-dep-1", "macro-missing-99"],
        },
    )
    info = native_macro.validate_native_macro(valid_path, g3_cfg)
    assert info["valid"] is True
    assert info["id"] == "macro-canyon-001"
    assert info["name"] == "CanyonKit"
    assert info["author"] == "Test"
    assert info["url"] == "https://example.com"
    assert info["source"] == "User"
    assert info["searchstring"] == "canyon"
    assert info["missing_dependencies"] == ["macro-missing-99"]
    assert info["in_gaea_folder"] is False
    assert "ports" not in info and "variables" not in info

    # GaeaVersion newer than installed reports version_compatible=False and a clear warning.
    future_path = tmp_path / "future.macro"
    _write_macro(
        future_path,
        {"Id": "macro-future", "Name": "Future", "GaeaVersion": "9.0.0.0"},
    )
    f_info = native_macro.validate_native_macro(future_path, g3_cfg)
    assert f_info["version_compatible"] is False
    assert any("9.0.0.0" in w for w in f_info["warnings"])

    # files.inspect_macro returns the validated JSON for .macro archives.
    inspected = json.loads(inspect_macro(str(valid_path)))
    assert inspected["kind"] == "native" and inspected["valid"] is True
    assert inspected["id"] == "macro-canyon-001"
def _g3_phase3_templates():
    from gaea_mcp.core.catalog import norm
    from gaea_mcp.core.templates import NodeTemplate, Templates, get_templates

    orig = get_templates()
    base = dict(orig.nodes)

    def _mk(
        name: str,
        jtype: str,
        ports: tuple[tuple[str, str], ...],
        params: dict[str, dict[str, object]],
    ) -> NodeTemplate:
        pkeys = tuple(params)
        lookup: dict[str, str] = {}
        for k, facts in params.items():
            lookup[norm(k)] = k
            gui = facts.get("gui")
            if isinstance(gui, str):
                lookup[norm(gui)] = k
        return NodeTemplate(
            name=name,
            json_type=jtype,
            version=None,
            key_order=(*pkeys, *orig.node_tail),
            param_keys=pkeys,
            ports=ports,
            instances=0,
            params=params,
            lookup=lookup,
            port_names=frozenset(p[0] for p in ports),
        )

    base["Vector"] = _mk(
        "Vector",
        "QuadSpinner.Gaea.Nodes.VX.Vector, Gaea.Nodes",
        (("In", "PrimaryIn"), ("Out", "PrimaryOut")),
        {
            "Spline": {"json": "object", "type": "object", "gui": "Spline", "n": 0, "proof": "schema"},
            "Mode": {"json": "str", "type": "enum", "gui": "Mode", "enum": ["Filled", "Outline"], "n": 0},
            "OutlineThickness": {
                "json": "float",
                "type": "float",
                "gui": "Outline Thickness",
                "range": [0.0, 1.0],
                "n": 0,
            },
            "Height": {"json": "float", "type": "float", "gui": "Height", "range": [0.0, 1.0], "n": 0},
        },
    )
    base["SRivers"] = _mk(
        "SRivers",
        "QuadSpinner.Gaea.Nodes.SRivers, Gaea.Nodes",
        (("In", "PrimaryIn, Required"), ("Out", "PrimaryOut"), ("Channels", "Out")),
        {
            "RiverNodes": {"json": "list", "type": "list", "gui": "River Nodes", "n": 0, "proof": "schema"},
        },
    )
    base["Road"] = _mk(
        "Road",
        "QuadSpinner.Gaea.Nodes.Road, Gaea.Nodes",
        (("In", "PrimaryIn, Required"), ("Out", "PrimaryOut")),
        {
            "RoadWidth": {
                "json": "float",
                "type": "float",
                "gui": "Road Width",
                "range": [1.0, 1000.0],
                "n": 0,
            },
            "RoadNodes": {"json": "list", "type": "list", "gui": "Road Nodes", "n": 0, "proof": "schema"},
        },
    )
    base["Construction"] = _mk(
        "Construction",
        "QuadSpinner.Gaea.Nodes.Construction, Gaea.Nodes",
        (("In", "PrimaryIn, Required"), ("Out", "PrimaryOut"), ("Terrain1", "In")),
        {
            "PortCount": {"json": "int", "type": "int", "gui": "PortCount", "n": 0, "proof": "schema"},
            "ConstructionLayers": {
                "json": "int",
                "type": "byte",
                "gui": "Construction Layers",
                "n": 0,
                "proof": "schema",
            },
            "Placements": {"json": "list", "type": "list", "gui": "Placements", "n": 0, "proof": "schema"},
        },
    )
    return Templates(
        nodes=base,
        modifiers=orig.modifiers,
        node_tail=orig.node_tail,
        port_keys=orig.port_keys,
        meta={**orig.meta, "gaea_version": "3.0.0.3000"},
    )


def test_vector_srivers_road_spline_authoring_and_spec_roundtrip(tmp_path: Path, g3_cfg) -> None:
    from gaea_mcp.core import catalog as cat
    from gaea_mcp.core import graph as g
    from gaea_mcp.core import splines, validator
    from gaea_mcp.core.errors import GaeaError
    from gaea_mcp.core.serializer import dumps, loads_raw, resolve
    from gaea_mcp.tools.catalog import _node_json

    doc = new_terrain(g3_cfg)
    tpls = _g3_phase3_templates()
    vtpl = g.lookup_template(tpls, "Vector")
    stpl = g.lookup_template(tpls, "SRivers")
    rtpl = g.lookup_template(tpls, "Road")

    # Vector with Bezier auto-handles
    vec, w_vec = g.create_node(
        doc,
        vtpl,
        {
            "Mode": "Outline",
            "OutlineThickness": 0.06,
            "Spline": {
                "points": [[0.15, 0.2], [0.5, 0.5], [0.85, 0.8]],
                "closed": False,
                "interpolation": "Bezier",
            },
        },
        name="HeroPath",
    )
    assert not w_vec
    sp_pts = vec["Spline"]["Points"]["$values"]
    assert len(sp_pts) == 3 and vec["Spline"]["Interpolation"] == "Bezier"
    assert sp_pts[1]["OutHandle"]["X"] > 0.0 and sp_pts[1]["InHandle"]["X"] < 0.0
    assert sp_pts[1]["OutHandle"]["X"] == pytest.approx(-sp_pts[1]["InHandle"]["X"], abs=1e-6)
    # Non-Bezier points store zero relative handle offsets (0, 0)
    vec_cr, _ = g.create_node(
        doc,
        vtpl,
        {"Spline": {"points": [[0.2, 0.3], [0.8, 0.7]], "interpolation": "CatmullRom"}},
        name="PlainCR",
    )
    cr_pt = vec_cr["Spline"]["Points"]["$values"][0]
    assert cr_pt["InHandle"] == {"X": 0.0, "Y": 0.0}
    assert cr_pt["OutHandle"] == {"X": 0.0, "Y": 0.0}
    assert splines.plain_spline2d(vec_cr["Spline"])["points"][0] == pytest.approx([0.2, 0.3], abs=1e-5)

    mtn = add_node(doc, template("Mountain"))
    sr, _ = g.create_node(
        doc,
        stpl,
        {"RiverNodes": [[0.2, 0.1], [0.45, 0.4], [0.8, 0.9]]},
        name="CanyonRiver",
    )
    rd, _ = g.create_node(
        doc,
        rtpl,
        {"RoadWidth": 25.0, "points": [[0.1, 0.5], [0.5, 0.45], [0.9, 0.55]]},
        name="CanyonRoad",
    )
    g.connect(doc, mtn["Id"], sr["Id"], "Out", "In")
    g.connect(doc, mtn["Id"], rd["Id"], "Out", "In")
    g.mark_export(doc, vec["Id"], vtpl, "vec", "EXR")

    issues = validator.validate(doc, g3_cfg, tpls, for_build=True)
    assert not [i for i in issues if i.level == "error"], issues

    # Serialize + reload
    reloaded = resolve(loads_raw(dumps(doc)))
    re_nodes = reloaded["Assets"]["$values"][0]["Terrain"]["Nodes"].values()
    re_vec = next(n for n in re_nodes if n["Name"] == "HeroPath")
    assert len(re_vec["Spline"]["Points"]["$values"]) == 3

    # to_spec -> from_spec round-trip preserves spline and paths
    spec_warnings: list[str] = []
    spec = g.to_spec(doc, tpls, "phase3_splines", spec_warnings)
    rebuilt = g.from_spec(spec, tpls, g3_cfg)
    r_nodes = {n["Name"]: n for n in rebuilt["Assets"]["$values"][0]["Terrain"]["Nodes"].values()}
    assert len(r_nodes["HeroPath"]["Spline"]["Points"]["$values"]) == 3
    assert len(r_nodes["CanyonRiver"]["RiverNodes"]["$values"]) == 3
    assert len(r_nodes["CanyonRoad"]["RoadNodes"]["$values"]) == 3

    # Invalid input raises cleanly
    with pytest.raises(GaeaError):
        splines.coerce_vector2_list([[0.5, 0.5]], "SRivers.RiverNodes")
    with pytest.raises(GaeaError):
        splines.coerce_spline2d({"points": [[0.1, 0.1], [0.9, 0.9]], "interpolation": "Bogus"})
    with pytest.raises(GaeaError) as exc_info:
        splines.coerce_spline2d({"points": [[0.1, 0.2], [0.9, 0.8]], "clsoed": True})
    assert exc_info.value.code == "unknown_param"
    with pytest.raises(GaeaError) as pt_err:
        splines.coerce_spline2d({"points": [{"position": [0.2, 0.3], "in_handel": [0.1, 0.0]}, [0.8, 0.7]]})
    assert pt_err.value.code == "unknown_param"
    with pytest.raises(GaeaError) as xy_err:
        splines.coerce_vector2_list([{"x": 0.2, "y": 0.3, "z": 0.4}, [0.8, 0.7]], "SRivers.RiverNodes")
    assert xy_err.value.code == "unknown_param"

    # Catalog detail metadata
    nodes_cat = cat.get_catalog().nodes
    if "Vector" in nodes_cat:
        assert "spline" in _node_json(nodes_cat["Vector"])
    if "SRivers" in nodes_cat:
        assert "path" in _node_json(nodes_cat["SRivers"])
    if "Road" in nodes_cat:
        assert "path" in _node_json(nodes_cat["Road"])


def test_construction_dynamic_ports_placements_and_spec_roundtrip(g3_cfg) -> None:
    from gaea_mcp.core import catalog as cat
    from gaea_mcp.core import constructor, validator
    from gaea_mcp.core import graph as g
    from gaea_mcp.core.errors import GaeaError
    from gaea_mcp.tools.catalog import _node_json

    doc = new_terrain(g3_cfg)
    tpls = _g3_phase3_templates()
    ctpl = g.lookup_template(tpls, "Construction")
    base = add_node(doc, template("Constant"))
    mtn = add_node(doc, template("Mountain"))
    vol = add_node(doc, template("Volcano"))
    hil = add_node(doc, template("Mountain"))

    cn, _ = g.create_node(
        doc,
        ctpl,
        {
            "Placements": [
                {"source": 0, "x": 0.25, "y": 0.5, "scale": 0.35, "blend": "Glue2", "mask": "Round"},
                {
                    "SourceIndex": 1,
                    "Transform": {"X": 0.75, "Y": 0.5, "HeightScale": 1.2},
                    "Composition": {"BlendMode": "Max", "Operation": "Union", "MaskBias": 0.3},
                },
                {"source": 2, "x": 0.5, "y": 0.2, "scale_x": 0.4, "scale_y": 0.25, "grounding": "Adaptive"},
            ]
        },
        name="Landforms",
    )
    assert cn["PortCount"] == 3
    assert cn["ConstructionLayers"] == 3
    # Color must fit signed 32-bit Int32 for Newtonsoft.Json deserialization in Gaea 3 Swarm
    for pl in cn["Placements"]["$values"]:
        assert -(2**31) <= pl["Color"] <= 2**31 - 1

    g.connect(doc, base["Id"], cn["Id"], "Out", "In")
    g.connect(doc, mtn["Id"], cn["Id"], "Out", "Terrain1")
    g.connect(doc, vol["Id"], cn["Id"], "Out", "Terrain2")
    g.connect(doc, hil["Id"], cn["Id"], "Out", "Terrain3")
    g.mark_export(doc, cn["Id"], ctpl, "const", "EXR")

    issues = validator.validate(doc, g3_cfg, tpls, for_build=False)
    assert not [i for i in issues if i.level == "error"], issues
    assert not [i for i in issues if i.code in ("unknown_port", "unconnected_placement")], issues

    spec = g.to_spec(doc, tpls, "phase3_const")
    rebuilt = g.from_spec(spec, tpls, g3_cfg)
    r_vals = rebuilt["Assets"]["$values"][0]["Terrain"]["Nodes"].values()
    r_cn = next(n for n in r_vals if n["Name"] == "Landforms")
    assert r_cn["PortCount"] == 3
    assert len(r_cn["Placements"]["$values"]) == 3
    assert r_cn["Placements"]["$values"][0]["Composition"]["BlendMode"] == "Glue2"
    assert r_cn["Placements"]["$values"][2]["Transform"]["Grounding"] == "Adaptive"

    with pytest.raises(GaeaError):
        constructor.coerce_placements([{"source": 0, "bogus_key": 1}])
    empty_cn, _ = g.create_node(doc, ctpl, name="EmptyConst")
    assert empty_cn["Placements"] == {"$values": []}
    assert constructor.COMPOSITION_DEFAULTS["Threshold"] == 0.02
    nodes_cat = cat.get_catalog().nodes
    if "Construction" in nodes_cat:
        cmeta = _node_json(nodes_cat["Construction"])
        assert "placements" in cmeta
        assert "Enterprise Floating" in cmeta["placements"]["license"]
        assert "Professional" in cmeta["placements"]["license"]
    assert any(i.code == "construction_swarm" for i in issues)
def test_canopy_height_model_mask_coverage_within_2pct_and_scatter_csv(tmp_path: Path) -> None:
    import csv

    import numpy as np
    import tifffile

    from gaea_mcp.core import canopy

    # Synthetic 64x64 CHM (1.0 m/px) with 3 distinct tree crowns above 2.0 m
    chm = np.zeros((64, 64), dtype=np.float32)
    yy, xx = np.ogrid[:64, :64]
    for cy, cx, radius, height in ((16, 16, 5, 18.5), (32, 40, 6, 24.0), (50, 22, 4, 12.2)):
        dist = np.sqrt((yy - cy) ** 2 + (xx - cx) ** 2)
        crown = np.maximum(0.0, height * (1.0 - dist / radius))
        chm = np.maximum(chm, crown.astype(np.float32))

    chm_path = tmp_path / "chm.tif"
    tifffile.imwrite(
        chm_path,
        chm,
        extratags=[
            (33550, "d", 3, (1.0, 1.0, 0.0), True),
            (33922, "d", 6, (0.0, 0.0, 0.0, 500000.0, 5000000.0, 0.0), True),
            (34735, "H", 16, (1, 1, 0, 3, 1024, 0, 1, 1, 3072, 0, 1, 32631, 3076, 0, 1, 9001), True),
        ],
    )
    res = canopy.process_canopy(chm_path, tmp_path / "out", "forest", min_height_m=2.0, min_spacing_m=6.0)
    assert Path(res["mask_file"]).is_file()
    assert Path(res["points_csv"]).is_file()
    assert res["coverage_within_2pct"] is True
    assert res["coverage_delta_pct"] <= 2.0
    assert res["point_count"] >= 3
    assert res["max_canopy_m"] == pytest.approx(24.0, abs=0.1)

    with Path(res["points_csv"]).open("r", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == res["point_count"]
    assert set(rows[0].keys()) == {"x_m", "y_m", "u", "v", "height_m"}


def test_dem_triangulation_facet_detector_flags_flat_sloped_planes(tmp_path: Path) -> None:
    import numpy as np
    import tifffile

    from gaea_mcp.core import facets

    # Curved hill with an embedded flat sloped planar patch (TIN facet)
    yy, xx = np.mgrid[0:64, 0:64].astype(np.float32)
    dem = 100.0 + 40.0 * np.sin(xx / 10.0) * np.cos(yy / 10.0)
    dem[20:36, 20:36] = 110.0 + 0.35 * (xx[20:36, 20:36] - 20.0)

    dem_path = tmp_path / "dem_facets.tif"
    tifffile.imwrite(
        dem_path,
        dem,
        extratags=[
            (33550, "d", 3, (2.0, 2.0, 0.0), True),
            (33922, "d", 6, (0.0, 0.0, 0.0, 960000.0, 6300000.0, 0.0), True),
            (34735, "H", 16, (1, 1, 0, 3, 1024, 0, 1, 1, 3072, 0, 1, 2154, 3076, 0, 1, 9001), True),
        ],
    )
    res = facets.detect_dem_facets(dem_path, tmp_path / "out", "dem", min_area_px=12, min_slope_deg=3.0)
    assert Path(res["mask_file"]).is_file()
    assert res["facet_regions"] >= 1
    assert res["facet_pixels"] >= 50
    assert res["facet_cover_pct"] > 1.0


def test_gps_camera_lambert93_and_utm_projection_roundtrip() -> None:
    from gaea_mcp.core import geocam
    from gaea_mcp.core.errors import GaeaError

    # EPSG:2154 origin definition: (46.5°N, 3.0°E) -> (700000.0, 6600000.0) exact
    e0, n0 = geocam.project_wgs84(46.5, 3.0, 2154)
    assert e0 == pytest.approx(700000.0, abs=0.01)
    assert n0 == pytest.approx(6600000.0, abs=0.01)

    # Point Sublime (Verdon Gorge, France) — Lambert-93 ~ (967800, 6305139)
    e93, n93 = geocam.project_wgs84(43.7945, 6.3270, 2154)
    assert 967000.0 < e93 < 970000.0
    assert 6304000.0 < n93 < 6306500.0

    # Zion Canyon (Utah, USA) — UTM Zone 12N (EPSG:32612) ~ (325500, 4125000)
    ez, nz = geocam.project_wgs84(37.2590, -112.9510, 32612)
    assert 324000.0 < ez < 329000.0
    assert 4122000.0 < nz < 4129000.0

    cam = geocam.gps_to_scene_camera(
        43.7945,
        6.3270,
        90.0,  # looking due east
        {"epsg": 2154, "center_easting": e93, "center_northing": n93, "width_m": 4000.0},
        eye_height_m=15.0,
        target_distance_m=1000.0,
    )
    assert cam["inside_tile"] is True
    assert cam["eye"] == [0.5, 0.5]
    assert cam["target"][0] == pytest.approx(0.75, abs=1e-4)
    assert cam["target"][1] == pytest.approx(0.5, abs=1e-4)
    assert cam["houdini"]["ry_deg"] == -90.0

    with pytest.raises(GaeaError) as exc_info:
        geocam.project_wgs84(43.79, 6.32, 99999)
    assert exc_info.value.code == "unsupported_epsg"


def test_pr9_review_regressions_facets_canopy_gps_and_file_safety(cfg, tmp_path: Path) -> None:
    import csv
    import math

    import numpy as np
    import tifffile
    from PIL import Image

    from gaea_mcp.core import canopy, facets, geocam
    from gaea_mcp.core import images as im
    from gaea_mcp.core.errors import GaeaError
    from gaea_mcp.core.images import write_sidecar
    from gaea_mcp.tools.preview import make_preview

    # 1. Facets: east-west and north-south curved slopes both return 0 facet pixels.
    yy, xx = np.mgrid[0:64, 0:64].astype(np.float64)
    ew = (100.0 + 30.0 * np.sin(xx / 6.0)).astype(np.float32)
    ns = (100.0 + 30.0 * np.sin(yy / 6.0)).astype(np.float32)
    for tag, arr in (("ew", ew), ("ns", ns)):
        p = tmp_path / f"{tag}.tif"
        tifffile.imwrite(
            p,
            arr,
            extratags=[(33550, "d", 3, (1.0, 1.0, 0.0), True)],
        )
        res = facets.detect_dem_facets(p, tmp_path / "f_out", tag, min_area_px=4, min_slope_deg=3.0)
        assert res["facet_pixels"] == 0, (tag, res)

    # 20-deg float32 plane at 1500 m altitude with 0.5 m spacing must still be detected.
    plane_1500 = (1500.0 + 0.5 * math.tan(math.radians(20.0)) * xx).astype(np.float32)
    p1500 = tmp_path / "plane1500.tif"
    tifffile.imwrite(
        p1500,
        plane_1500,
        extratags=[(33550, "d", 3, (0.5, 0.5, 0.0), True)],
    )
    r1500 = facets.detect_dem_facets(p1500, tmp_path / "f_out", "p1500", min_area_px=12, min_slope_deg=3.0)
    assert r1500["facet_cover_pct"] > 90.0, r1500

    # 2. Canopy: 16 isolated cone trees -> exactly 16 peaks with pairwise distance >= min_spacing_m.
    chm = np.zeros((128, 128), dtype=np.float32)
    gy, gx = np.ogrid[:128, :128]
    for ri in range(4):
        for ci in range(4):
            cy, cx = 16 + ri * 32, 16 + ci * 32
            dist = np.sqrt((gy - cy) ** 2 + (gx - cx) ** 2)
            crown = np.maximum(0.0, 18.0 * (1.0 - dist / 6.0)).astype(np.float32)
            chm = np.maximum(chm, crown)
    chm_p = tmp_path / "cones16.tif"
    tifffile.imwrite(chm_p, chm, extratags=[(33550, "d", 3, (1.0, 1.0, 0.0), True)])
    rc = canopy.process_canopy(chm_p, tmp_path / "c_out", "cones16", min_height_m=2.0, min_spacing_m=4.0)
    assert rc["point_count"] == 16 and rc["total_peaks_found"] == 16 and not rc["capped"], rc
    with Path(rc["points_csv"]).open("r", encoding="utf-8") as fh:
        pts = [(float(r["x_m"]), float(r["y_m"])) for r in csv.DictReader(fh)]
    for i in range(len(pts)):
        for j in range(i + 1, len(pts)):
            assert math.hypot(pts[i][0] - pts[j][0], pts[i][1] - pts[j][1]) >= 4.0

    # Cap triggers spatial thinning + capped=True + note.
    rc_cap = canopy.process_canopy(
        chm_p, tmp_path / "c_out", "cones16_cap", min_height_m=2.0, min_spacing_m=4.0, max_points=6
    )
    assert rc_cap["capped"] is True and rc_cap["total_peaks_found"] == 16 and rc_cap["point_count"] == 6
    assert any("capped from 16 to 6" in n for n in rc_cap["notes"])

    # 3. GPS: uses DEM auto_width_m (1536 m), not Gaea terrain width (5000 m), rejects out-of-tile & rotated.
    bdir = tmp_path / "gps_build"
    bdir.mkdir()
    hpath = bdir / "Height_Out.png"
    hm_arr = np.round(np.clip(0.2 + 0.5 * (xx / 63.0), 0.0, 1.0) * 65535.0).astype(np.uint16)
    Image.fromarray(hm_arr).save(hpath)
    src_dem = tmp_path / "dem_1536.png"
    Image.fromarray(hm_arr).save(src_dem)
    e_c, n_c = geocam.project_wgs84(43.7945, 6.3270, 2154)
    # 1536 m wide DEM: corner easting = center - 768, northing = center + 768
    write_sidecar(
        src_dem,
        {
            "crs": {"epsg": 2154, "model_type": "projected"},
            "origin": [e_c - 768.0, n_c + 768.0],
            "pixel_spacing": [3.0, -3.0],
            "raster_px": [512, 512],
            "auto_width_m": 1536.0,
            "has_rotation": False,
        },
    )
    from gaea_mcp.core.serializer import write_terrain

    tdoc = new_terrain(cfg)
    nodes(tdoc)["101"] = {
        "Id": 101,
        "Name": "Import",
        "$type": "QuadSpinner.Gaea.Nodes.File, Gaea.Nodes",
        "Filename": str(src_dem),
        "Ports": {"$values": []},
    }
    write_terrain(tdoc, bdir / ".build.terrain", cfg=cfg)
    (bdir / "build_manifest.json").write_text(
        json.dumps({"scale": {"width_m": 5000.0, "relief_m": 1000.0}}),
        encoding="utf-8",
    )
    # Point 384 m east of center must land at u = 0.75 (384 / 1536 = 0.25) -> NOT 0.577.
    # Compute lat/lon for point near easting + 384 m (approx +0.00478 deg lon at 43.7945N).
    res_gps = make_preview("render3d", file=str(hpath), gps=[43.7945, 6.33178], azimuth=90.0, size=128)
    assert isinstance(res_gps, list) and "gps camera:" in res_gps[0]
    assert "houdini (" in res_gps[0] and "blender (" in res_gps[0]
    assert "0.7" in res_gps[0]  # u around 0.75, not 0.577

    # Out-of-tile GPS (Paris) must fail cleanly.
    with pytest.raises(GaeaError) as out_err:
        make_preview("render3d", file=str(hpath), gps=[48.8566, 2.3522], size=128)
    assert out_err.value.code == "gps_outside_tile"

    # gps on image action and gps+eye must fail cleanly.
    with pytest.raises(GaeaError) as act_err:
        make_preview("image", file=str(hpath), gps=[43.7945, 6.3270])
    assert act_err.value.code == "bad_arguments"
    with pytest.raises(GaeaError) as eye_err:
        make_preview("render3d", file=str(hpath), gps=[43.7945, 6.3270], eye=[0.5, 0.5])
    assert eye_err.value.code == "bad_arguments"

    # Rotated GeoTIFF must fail cleanly.
    write_sidecar(
        src_dem,
        {
            "crs": {"epsg": 2154, "model_type": "projected"},
            "origin": [e_c - 768.0, n_c + 768.0],
            "pixel_spacing": [3.0, -3.0],
            "raster_px": [512, 512],
            "auto_width_m": 1536.0,
            "has_rotation": True,
        },
    )
    with pytest.raises(GaeaError) as rot_err:
        make_preview("render3d", file=str(hpath), gps=[43.7945, 6.3270], size=128)
    assert rot_err.value.code == "rotated_raster"

    # Taller-than-wide DEM cropped to square auto_width_m=512 uses 512 m for both axes.
    write_sidecar(
        src_dem,
        {
            "crs": {"epsg": 2154, "model_type": "projected"},
            "origin": [e_c - 256.0, n_c + 512.0],
            "pixel_spacing": [2.0, -2.0],
            "raster_px": [256, 512],
            "auto_width_m": 512.0,
            "has_rotation": False,
        },
    )
    # 150 m north of center -> v = 0.5 - 150/512 ≈ 0.207 (not 0.354).
    res_tall = make_preview("render3d", file=str(hpath), gps=[43.79585, 6.3270], azimuth=0.0, size=128)
    assert isinstance(res_tall, list) and "0.2" in res_tall[0]
    # 300 m north of center is in the cropped-away region (> 256 m) -> must raise gps_outside_tile.
    with pytest.raises(GaeaError) as crop_err:
        make_preview("render3d", file=str(hpath), gps=[43.7972, 6.3270], azimuth=0.0, size=128)
    assert crop_err.value.code == "gps_outside_tile"
    # gps combined with target must raise bad_arguments.
    with pytest.raises(GaeaError) as tgt_err:
        make_preview("render3d", file=str(hpath), gps=[43.7945, 6.3270], target=[0.5, 0.5], size=128)
    assert tgt_err.value.code == "bad_arguments"

    # 4. File safety: clean_name rejects traversal and repeated calls do not overwrite.
    import asyncio

    from mcp.client.client import Client

    from gaea_mcp.core.sandbox import clean_name
    from gaea_mcp.server import mcp

    with pytest.raises(GaeaError) as bad_n:
        clean_name("../../../x")
    assert bad_n.value.code == "bad_name"

    async def _test_images_safety() -> None:
        async with Client(mcp) as client:
            bad = (
                await client.call_tool(
                    "images",
                    {"action": "make_mask", "image_path": str(chm_p), "mode": "canopy", "name": "../../../x"},
                )
            ).content[0].text
            assert "bad_name" in bad
            c1 = json.loads(
                (
                    await client.call_tool(
                        "images",
                        {
                            "action": "make_mask",
                            "image_path": str(chm_p),
                            "mode": "canopy",
                            "name": "repeat_test",
                            "detail": True,
                        },
                    )
                )
                .content[0]
                .text
            )
            c2 = json.loads(
                (
                    await client.call_tool(
                        "images",
                        {
                            "action": "make_mask",
                            "image_path": str(chm_p),
                            "mode": "canopy",
                            "name": "repeat_test",
                            "detail": True,
                        },
                    )
                )
                .content[0]
                .text
            )
            assert c1["mask_file"] != c2["mask_file"]
            assert c1["points_csv"] != c2["points_csv"]
            assert Path(c1["mask_file"]).parent == im.inputs_dir(cfg).resolve()
            f1 = json.loads(
                (
                    await client.call_tool(
                        "images",
                        {
                            "action": "make_mask",
                            "image_path": str(p1500),
                            "mode": "facets",
                            "name": "repeat_f",
                            "detail": True,
                        },
                    )
                )
                .content[0]
                .text
            )
            f2 = json.loads(
                (
                    await client.call_tool(
                        "images",
                        {
                            "action": "make_mask",
                            "image_path": str(p1500),
                            "mode": "facets",
                            "name": "repeat_f",
                            "detail": True,
                        },
                    )
                )
                .content[0]
                .text
            )
            assert f1["mask_file"] != f2["mask_file"]

    asyncio.run(_test_images_safety())


def test_tiled_previews_mosaic_single_tile_and_corridor_filter(tmp_path: Path, g3_cfg) -> None:
    import numpy as np
    from PIL import Image

    from gaea_mcp.core import housekeeping as hk
    from gaea_mcp.core import tiles
    from gaea_mcp.core.errors import GaeaError
    from gaea_mcp.tools.preview import make_preview

    bdir = tmp_path / "tiled_canyon_001"
    node_dir = bdir / "Mountain"
    node_dir.mkdir(parents=True)
    (bdir / "build_manifest.json").write_text(
        json.dumps({"scale": {"width_m": 8000, "relief_m": 1000}}),
        encoding="utf-8",
    )
    # 2x2 grid of 64x64 16-bit height tiles with a real slope
    ramp = np.linspace(0, 50000, 64, dtype=np.uint16)
    tile_img = np.tile(ramp, (64, 1))
    for ty in range(2):
        for tx in range(2):
            Image.fromarray(tile_img).save(node_dir / f"canyon_height_Out_y{ty}_x{tx}.png")

    mosaic = json.loads(str(make_preview("stats", file=str(bdir), detail=True)))
    assert mosaic["kind"] == "height"
    assert mosaic["tiles"] == [2, 2]
    assert mosaic["width"] == 128
    assert mosaic["height"] == 128
    assert mosaic["scale"]["width_m"] == 8000.0

    one_by_arg = json.loads(str(make_preview("stats", file=str(bdir), tile=[1, 1], detail=True)))
    assert "tiles" not in one_by_arg
    assert one_by_arg["width"] == 64
    assert one_by_arg["scale"]["width_m"] == 4000.0

    # Single tile passed directly via file= must report the same physical tile width and slope
    one_by_file = json.loads(
        str(make_preview("stats", file=str(node_dir / "canyon_height_Out_y1_x1.png"), detail=True))
    )
    assert one_by_file["width"] == 64
    assert one_by_file["scale"]["width_m"] == 4000.0
    assert one_by_file["mean_slope_deg"] == one_by_arg["mean_slope_deg"]

    # Single tile alone in a folder still gets its grid width from .build.terrain (Gaea 3 CountPerAxis)
    solo_dir = tmp_path / "solo_tile_build"
    solo_dir.mkdir()
    (solo_dir / "build_manifest.json").write_text(
        json.dumps({"scale": {"width_m": 8000, "relief_m": 1000}}),
        encoding="utf-8",
    )
    (solo_dir / ".build.terrain").write_text(
        json.dumps(
            {
                "Assets": {
                    "$values": [
                        {
                            "Terrain": {"Nodes": {}},
                            "BuildDefinition": {
                                "Sizing": {"Resolution": 4096},
                                "Tiles": {"CountPerAxis": 4},
                            },
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    solo_tile = solo_dir / "height_Out_y2_x1.png"
    Image.fromarray(tile_img).save(solo_tile)
    solo_stats = json.loads(str(make_preview("stats", file=str(solo_tile), detail=True)))
    assert solo_stats["scale"]["width_m"] == 2000.0

    # Corridor tile filtering keeps untiled files + requested X column only
    all_files = [*hk.build_files(bdir), bdir / "build_manifest.json"]
    kept = tiles.filter_files_by_tiles(all_files, tiles_x=[1])
    kept_names = [p.name for p in kept]
    assert "canyon_height_Out_y0_x1.png" in kept_names
    assert "canyon_height_Out_y1_x1.png" in kept_names
    assert "canyon_height_Out_y0_x0.png" not in kept_names
    assert "build_manifest.json" in kept_names
    with pytest.raises(GaeaError) as exc_info:
        tiles.filter_files_by_tiles(all_files, tiles_x=[5])
    assert exc_info.value.code == "unknown_tile"


def test_tiled_previews_review_regressions(tmp_path: Path, g3_cfg) -> None:
    import numpy as np
    from PIL import Image

    from gaea_mcp.core import tiles
    from gaea_mcp.core.errors import GaeaError
    from gaea_mcp.tools.preview import make_preview

    # 1. Snow-first color mosaic: white (0, 0) tile must not turn the whole color mosaic grey
    color_dir = tmp_path / "snow_first_color"
    color_dir.mkdir()
    white = np.full((32, 32, 3), 255, dtype=np.uint8)
    red = np.zeros((32, 32, 3), dtype=np.uint8)
    red[:, :, 0] = 220
    red[:, :, 1] = 40
    red[:, :, 2] = 40
    Image.fromarray(white, mode="RGB").save(color_dir / "SatMap_Out_y0_x0.png")
    Image.fromarray(red, mode="RGB").save(color_dir / "SatMap_Out_y0_x1.png")
    Image.fromarray(white, mode="RGB").save(color_dir / "SatMap_Out_y1_x0.png")
    Image.fromarray(white, mode="RGB").save(color_dir / "SatMap_Out_y1_x1.png")

    logical, tsets = tiles.group_outputs(tiles.discover_image_files(color_dir), color_dir)
    assert len(logical) == 1
    loaded, (full_w, full_h) = tiles.load_mosaic(tsets[logical[0]])
    assert (full_w, full_h) == (64, 64)
    assert loaded.is_color is True
    assert loaded.data.ndim == 3
    assert float(loaded.data[:, :, 0].mean()) > float(loaded.data[:, :, 1].mean())

    color_stats = json.loads(str(make_preview("stats", file=str(color_dir), detail=True)))
    assert color_stats["kind"] == "color"

    # 2. Missing column (3x3 without x=1) and missing single tile (2x2 without (1, 1)) refused on mosaic
    gap_dir = tmp_path / "gap_col_build"
    gap_dir.mkdir()
    flat = np.full((16, 16), 30000, dtype=np.uint16)
    for ty in range(3):
        for tx in (0, 2):
            Image.fromarray(flat).save(gap_dir / f"Height_Out_y{ty}_x{tx}.png")
    with pytest.raises(GaeaError) as exc_gap:
        make_preview("stats", file=str(gap_dir))
    assert exc_gap.value.code == "missing_tiles"

    partial_dir = tmp_path / "partial_2x2"
    partial_dir.mkdir()
    for tx, ty in ((0, 0), (1, 0), (0, 1)):
        Image.fromarray(flat).save(partial_dir / f"Height_Out_y{ty}_x{tx}.png")
    with pytest.raises(GaeaError) as exc_part:
        make_preview("stats", file=str(partial_dir))
    assert exc_part.value.code == "missing_tiles"
    # Single-tile inspection still works on an incomplete build
    ok_tile = json.loads(str(make_preview("stats", file=str(partial_dir), tile=[0, 0], detail=True)))
    assert ok_tile["width"] == 16

    # 3. NodeSubFolder duplicate filenames stay two separate logical outputs
    dup_dir = tmp_path / "dup_subfolders"
    (dup_dir / "Erosion").mkdir(parents=True)
    (dup_dir / "Mountain").mkdir(parents=True)
    low = np.full((16, 16), 10000, dtype=np.uint16)
    high = np.full((16, 16), 50000, dtype=np.uint16)
    for ty in range(2):
        for tx in range(2):
            Image.fromarray(low).save(dup_dir / "Erosion" / f"Height_Out_y{ty}_x{tx}.png")
            Image.fromarray(high).save(dup_dir / "Mountain" / f"Height_Out_y{ty}_x{tx}.png")

    all_rows = json.loads(str(make_preview("stats", file=str(dup_dir), output="all", detail=True)))
    assert len(all_rows) == 2
    erosion_only = json.loads(
        str(make_preview("stats", file=str(dup_dir), output="Erosion/Height", detail=True))
    )
    mountain_only = json.loads(
        str(make_preview("stats", file=str(dup_dir), output="Mountain/Height", detail=True))
    )
    assert "Erosion" in erosion_only["file"]
    assert "Mountain" in mountain_only["file"]
    assert mountain_only["mean"] > erosion_only["mean"]


def test_houdini_export_review_fixes(tmp_path: Path, g3_cfg, monkeypatch) -> None:
    from typing import Any

    import numpy as np
    from PIL import Image

    from gaea_mcp.core import houdini

    bdir = tmp_path / "houdini_build_001"
    (bdir / "Height").mkdir(parents=True)
    (bdir / "FlowMask").mkdir(parents=True)
    (bdir / "build_manifest.json").write_text(
        json.dumps({"scale": {"width_m": 4000, "relief_m": 1000}}),
        encoding="utf-8",
    )
    ramp = np.linspace(0, 50000, 32, dtype=np.uint16)
    height_img = np.tile(ramp, (32, 1))
    mask_img = np.full((32, 32), 20000, dtype=np.uint16)
    # Same basename in two NodeSubFolder dirs -> must not collide when copy_maps=True
    for ty in range(2):
        for tx in range(2):
            Image.fromarray(height_img).save(bdir / "Height" / f"Out_y{ty}_x{tx}.png")
            Image.fromarray(mask_img).save(bdir / "FlowMask" / f"Out_y{ty}_x{tx}.png")

    fake_hython = tmp_path / "hython.exe"
    fake_hython.write_text("", encoding="utf-8")
    monkeypatch.setattr(houdini, "find_hython", lambda *a, **k: fake_hython)

    verify_override: dict[str, Any] = {
        "layers": ["height", "flowmask"],
        "hf_span_x_m": 4000.0,
        "hf_span_z_m": 4000.0,
        "mesh": {
            "x_min_m": -2000.0,
            "x_max_m": 2000.0,
            "y_min_m": 0.0,
            "y_max_m": 760.0,
            "z_min_m": -2000.0,
            "z_max_m": 2000.0,
            "span_x_m": 4000.0,
            "span_y_m": 760.0,
            "span_z_m": 4000.0,
            "points": 1024,
            "prims": 961,
        },
        "usd": {
            "span_x_m": 4000.0,
            "span_y_m": 760.0,
            "span_z_m": 4000.0,
            "y_min_m": 0.0,
            "y_max_m": 760.0,
            "meters_per_unit": 1.0,
            "up_axis": "Y",
            "materials": 4,
            "geom_prims": 4,
            "bound_prims": 4,
            "bytes": 4096,
        },
    }
    seen_specs: list[dict[str, Any]] = []

    def fake_run(_hython: Path, mode: str, spec_path: Path, _out_path: Path) -> dict[str, Any]:
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        if mode == "build":
            seen_specs.append(spec)
            out_dir = Path(spec["output_dir"])
            hip = out_dir / f"{spec['name']}.hiplc"
            usd = out_dir / f"{spec['name']}.usdc"
            hip.write_text("hip", encoding="utf-8")
            usd.write_text("usd", encoding="utf-8")
            return {
                "hip_file": str(hip),
                "usd_file": str(usd),
                "houdini_version": "21.0.0",
                "license": "Indie",
            }
        return verify_override

    monkeypatch.setattr(houdini, "_run_hython", fake_run)

    out_folder = tmp_path / "scene_out"
    res = houdini.make_scene(bdir, out_folder, "canyon", copy_maps=True, cfg=g3_cfg)
    assert all(res["checks"].values()), res["checks"]
    # Both Height/Out_y0_x0.png and FlowMask/Out_y0_x0.png exist separately under maps/
    assert (out_folder / "maps" / "Height" / "Out_y0_x0.png").is_file()
    assert (out_folder / "maps" / "FlowMask" / "Out_y0_x0.png").is_file()
    first_bytes = (out_folder / "maps" / "Height" / "Out_y0_x0.png").read_bytes()

    # Overwrite source tile with new relief and re-export -> copy_maps must refresh stale maps
    updated_img = np.tile(np.linspace(0, 60000, 32, dtype=np.uint16), (32, 1))
    Image.fromarray(updated_img).save(bdir / "Height" / "Out_y0_x0.png")
    houdini.make_scene(bdir, out_folder, "canyon", copy_maps=True, cfg=g3_cfg)
    second_bytes = (out_folder / "maps" / "Height" / "Out_y0_x0.png").read_bytes()
    assert second_bytes != first_bytes
    assert second_bytes == (bdir / "Height" / "Out_y0_x0.png").read_bytes()

    # Flat 0 m Houdini mesh must FAIL relief_within_scale_m when source terrain has relief
    verify_override["mesh"]["span_y_m"] = 0.0
    verify_override["mesh"]["y_max_m"] = 0.0
    res_flat = houdini.make_scene(bdir, out_folder, "canyon", copy_maps=False, cfg=g3_cfg)
    assert res_flat["checks"]["relief_within_scale_m"] is False

    # Unbound USD prims must FAIL usd_materials_bound even when /World/Looks has materials
    verify_override["mesh"]["span_y_m"] = 760.0
    verify_override["usd"]["bound_prims"] = 2
    res_unbound = houdini.make_scene(bdir, out_folder, "canyon", copy_maps=False, cfg=g3_cfg)
    assert res_unbound["checks"]["usd_materials_bound"] is False


def test_unreal_landscape_export_and_review_fixes(tmp_path: Path, g3_cfg) -> None:
    import numpy as np
    from PIL import Image

    from gaea_mcp.core import unreal
    from gaea_mcp.core.errors import GaeaError

    bdir = tmp_path / "ue_tiled_build"
    bdir.mkdir()
    (bdir / "build_manifest.json").write_text(
        json.dumps({"scale": {"width_m": 4000, "relief_m": 2500}}),
        encoding="utf-8",
    )
    # Minimal .build.terrain where SlopeMask is a Slope node whose primary port defaults to height
    (bdir / ".build.terrain").write_text(
        json.dumps(
            {
                "Assets": {
                    "$values": [
                        {
                            "Terrain": {
                                "Nodes": {
                                    "101": {
                                        "Id": 101,
                                        "Name": "SlopeMask",
                                        "$type": "QuadSpinner.Gaea.Nodes.Slope, Gaea.Nodes",
                                        "Ports": {
                                            "$values": [
                                                {
                                                    "Name": "Out",
                                                    "Type": "PrimaryOut",
                                                    "IsExporting": True,
                                                }
                                            ]
                                        },
                                        "SaveDefinition": {
                                            "Filename": "SlopeMask",
                                            "Format": "PNG8",
                                            "IsEnabled": True,
                                        },
                                    }
                                }
                            },
                            "BuildDefinition": {"Sizing": {"Resolution": 256}},
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    # 2x2 sloped height tiles + SlopeMask + SatMap color
    yy, xx = np.meshgrid(np.linspace(0, 1, 128), np.linspace(0, 1, 128), indexing="ij")
    for ty in range(2):
        for tx in range(2):
            h_tile = np.clip((xx + tx) * 0.35 + (yy + ty) * 0.15, 0.0, 1.0)
            Image.fromarray(np.round(h_tile * 65535.0).astype(np.uint16)).save(
                bdir / f"Height_Out_y{ty}_x{tx}.png"
            )
            slope_tile = np.full((128, 128), 180, dtype=np.uint8)
            Image.fromarray(slope_tile, mode="L").save(bdir / f"SlopeMask_y{ty}_x{tx}.png")
            color_tile = np.zeros((128, 128, 3), dtype=np.uint8)
            color_tile[:, :, 0] = 190
            color_tile[:, :, 1] = 120
            color_tile[:, :, 2] = 80
            Image.fromarray(color_tile, mode="RGB").save(bdir / f"SatMap_Out_y{ty}_x{tx}.png")

    # 1. Tiled export uses shared vertex grid -> 0.0 m border seam, SlopeMask packed, notes present
    tiled_dir = tmp_path / "ue_tiled_out"
    res_tiled = unreal.export_unreal(bdir, tiled_dir, "canyon", ue_size=127, ue_tiled=True, cfg=g3_cfg)
    assert all(res_tiled["checks"].values()), res_tiled["checks"]
    assert res_tiled["seam_median_m"] == 0.0
    assert res_tiled["seam_max_m"] == 0.0
    assert res_tiled["checks"]["seam_max_under_10cm"] is True
    assert "slopemask" in res_tiled["tiles"][0]["masks"]["weightmaps"]
    assert any("SatMap" in n or "Color map" in n for n in res_tiled["notes"])

    # 2. Re-exporting 1 tile to the same folder removes the 3 stale tiles
    assert (tiled_dir / "canyon_x1_y1.r16").is_file()
    res_one = unreal.export_unreal(
        bdir, tiled_dir, "canyon", ue_size=127, tiles_x=[0], tiles_y=[0], ue_tiled=True, cfg=g3_cfg
    )
    assert res_one["exported_tiles"] == 1
    assert (tiled_dir / "canyon_x0_y0.r16").is_file()
    assert not (tiled_dir / "canyon_x1_y1.r16").exists()
    assert not (tiled_dir / "canyon_x1_y0.r16").exists()
    assert not (tiled_dir / "canyon_x0_y1.r16").exists()

    # 3. Single stitched Landscape with auto-clamped size emits resampling note
    single_dir = tmp_path / "ue_single_out"
    res_single = unreal.export_unreal(bdir, single_dir, "canyon", ue_size=None, ue_tiled=False, cfg=g3_cfg)
    assert all(res_single["checks"].values()), res_single["checks"]
    assert res_single["ue_size"] == 253
    assert any(
        "Resampled from 256 px to nearest valid UE5 Landscape size 253 px" in n
        for n in res_single["notes"]
    )
    assert "slopemask" in res_single["masks"]["weightmaps"]

    # 4. Non-square stitched subset rejected
    with pytest.raises(GaeaError) as exc_ns:
        unreal.export_unreal(bdir, tmp_path / "ue_bad", "canyon", tiles_x=[0], tiles_y=[0, 1], ue_tiled=False)
    assert exc_ns.value.code == "non_square_tiles"


def test_horizon_skirt_and_review_fixes(tmp_path: Path, g3_cfg) -> None:
    import numpy as np
    from PIL import Image

    from gaea_mcp.core import horizon

    # 1. Auto mode: smooth continuation passes <5 m seam and keeps hero border un-depressed
    hero = np.full((64, 64), 0.28, dtype=np.float32)  # 700 m on 2500 m relief
    out_auto = horizon.prepare_horizon(
        hero,
        (-2500.0, 2500.0, -2500.0, 2500.0),
        relief_m=2500.0,
        base_altitude_m=0.0,
        out_folder=tmp_path / "auto",
        name="hero",
        horizon_source="auto",
        horizon_res=256,
    )
    assert out_auto["seam_under_5m"] is True
    assert out_auto["seam_median_m"] < 2.0
    # Verify interior depression is inset (center is depressed, hero border is not dropped by 50 m)
    with Image.open(out_auto["height_file"]) as img:
        arr01 = np.asarray(img, dtype=np.float32) / 65535.0
    recon_m = arr01 * out_auto["relief_m"] + out_auto["base_altitude_m"]
    center_m = float(recon_m[128, 128])
    # Hero border sits at 1/3 and 2/3 of the 3x-wide grid (~index 85 and 170)
    border_m = float(recon_m[85, 128])
    assert abs(border_m - 700.0) < 3.0
    assert center_m < 700.0 - 20.0

    # 2. All-white external image (~1800 m raw mismatch) MUST fail seam_under_5m
    white_path = tmp_path / "all_white.png"
    Image.fromarray(np.full((64, 64), 65535, dtype=np.uint16)).save(white_path)
    out_bad = horizon.prepare_horizon(
        hero,
        (-2500.0, 2500.0, -2500.0, 2500.0),
        relief_m=2500.0,
        base_altitude_m=0.0,
        out_folder=tmp_path / "white",
        name="hero",
        horizon_source=str(white_path),
        horizon_res=256,
    )
    assert out_bad["raw_seam_median_m"] > 1500.0
    assert out_bad["seam_under_5m"] is False

    # 3. External DEM in raw metres (float32 TIFF) is NOT clipped to a flat plateau
    dem_path = tmp_path / "dem_metres.tif"
    yy, xx = np.meshgrid(np.linspace(0, 1, 64), np.linspace(0, 1, 64), indexing="ij")
    dem_m = (600.0 + 400.0 * xx + 200.0 * yy).astype(np.float32)
    Image.fromarray(dem_m, mode="F").save(dem_path)
    out_dem = horizon.prepare_horizon(
        hero,
        (-2500.0, 2500.0, -2500.0, 2500.0),
        relief_m=2500.0,
        base_altitude_m=0.0,
        out_folder=tmp_path / "dem",
        name="hero",
        horizon_source=str(dem_path),
        horizon_res=256,
    )
    assert out_dem["external_units"] == "metres"
    assert any("metres" in n for n in out_dem["notes"])
    with Image.open(out_dem["height_file"]) as img:
        dem_arr01 = np.asarray(img, dtype=np.float32) / 65535.0
    dem_out_m = dem_arr01 * out_dem["relief_m"] + out_dem["base_altitude_m"]
    # Outer pixels should reflect the 600..1200 m DEM gradient, not a flat 2500 m plateau
    assert float(dem_out_m[0, :].max()) < 1500.0
    assert float(dem_out_m[0, :].std()) > 20.0
