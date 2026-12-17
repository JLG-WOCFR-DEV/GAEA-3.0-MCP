"""The Gaea 3 port: file layout, Gaea 2 rewrites, node classes, export formats, Swarm's report.

Like the other tests these need no Gaea install: a fake Gaea 3 folder is made where one is needed.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from gaea_mcp import config as config_module
from gaea_mcp import setup
from gaea_mcp.core import builddef as bd
from gaea_mcp.core import formats, g3compat, swarm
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
