"""Gaea 3.0.0.3000 compatibility and regressions, without a Gaea install."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from gaea_mcp import setup
from gaea_mcp.core import graph, swarm, validator
from gaea_mcp.core.errors import GaeaError
from gaea_mcp.core.params import ParamInfo, coerce, param_info
from gaea_mcp.core.templates import templates_from_data
from gaea_mcp.tools import catalog


@pytest.fixture
def templates():
    names = ("Mountain", "Flow", "Math", "Mesher", "TextureBaker", "Pond")
    cat = SimpleNamespace(nodes={name: SimpleNamespace(params=[]) for name in names})
    data = {
        "meta": {"gaea_version": "3.0.0.3000"},
        "nodes": {},
        "node_tail": ["Id", "Name", "Position", "Ports"],
        "port_keys": [],
        "modifier_tail": [],
        "modifiers": {},
    }
    unmapped = {"coverage": {}}
    setup.apply_g3_schema(
        data,
        unmapped,
        setup.load_g3_schema(),
        cat,
        make={"Mountain", "FlowMap", "MathX", "TextureBaker", "Mesher"},
    )
    assert unmapped["coverage"]["node_types_with_template"] == 5
    assert unmapped["nodes_without_template"] == ["Pond"]
    assert unmapped["nodes_not_in_nodes_json"] == []
    return templates_from_data(data, unmapped)


def test_native_aliases_roundtrip(templates):
    assert templates.node("flow") is templates.node("FlowMap")
    assert graph.lookup_template(templates, "Math").name == "MathX"
    assert graph.lookup_template(templates, "MathX").key("Normalized Coordinates") == "NormalizedCoordinates"
    assert param_info(templates.node("Flow"), "Flow Length").bounds == (0, 1)
    assert {"MathX", "TextureBaker"} <= setup.g3_accepted("schema_nodes")


def test_catalog_exposes_slider(templates, monkeypatch):
    from gaea_mcp.core.catalog import Node, Param

    monkeypatch.setattr(catalog, "get_templates", lambda: templates)
    node = Node("Flow", "", (Param("Flow Length", "float", "", ""),))
    desc = catalog._node_json(node)
    assert desc["saved_type"] == "FlowMap"
    assert desc["params"][0]["range"] == [0, 1]


def test_g2_has_no_g3_aliases(templates):
    templates.meta["gaea_version"] = "2.3.0.1"
    with pytest.raises(GaeaError) as e:
        graph.lookup_template(templates, "Math")
    assert e.value.code == "unknown_node"


@pytest.mark.parametrize(
    "kind", ["FileSequence", "Macro", "MacroName", "CutNoise", "Pond", "SpectralEmbedder"]
)
def test_blocked_templates_have_specific_advice(templates, kind):
    with pytest.raises(GaeaError) as e:
        graph.lookup_template(templates, kind)
    assert e.value.code == "node_unsupported"
    assert e.value.fix


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("float", float("nan")),
        ("float", float("inf")),
        ("float", 1e100),
        ("int", -2147483649),
        ("int", 1.3),
        ("int", True),
        ("color", [1.2, 0, 0]),
        ("float2", [0, float("-inf")]),
    ],
)
def test_bad_numbers_are_tool_errors(kind, value):
    with pytest.raises(GaeaError) as e:
        coerce(ParamInfo("test", True, kind), value)
    assert e.value.code == "bad_value"


def test_slider_bounds_are_advisory(templates):
    for key, value in (("Height", 2.5), ("Seed", 1133587328)):
        info = param_info(templates.node("Mountain"), key)
        assert coerce(info, value) == value
        assert info.range_warning(value)
        assert info.range_warning(1) is None


def test_wrong_mesh_input(templates, cfg):
    spec = {
        "nodes": [{"id": "m", "type": "Mountain"}, {"id": "b", "type": "TextureBaker"}],
        "edges": [{"from": "m", "to": "b"}],
        "exports": [{"node": "b", "format": "PNG16"}],
    }
    doc = graph.from_spec(spec, templates, cfg)
    issues = validator.validate(doc, SimpleNamespace(major=3), templates, for_build=True)
    assert any(i.code == "texture_baker_mesh" and i.level == "error" for i in issues)


def test_report_reconciles_export_events_and_files(tmp_path: Path):
    log = tmp_path / swarm.CONSOLE_FILE
    log.write_text(
        "Gaea Build Swarm 3.0.0.3000\nBuilding terrain...\nBuilding Bake - A...\n"
        "Exporting Bake - A - missing.png...\nExporting Mesh - actual.obj...\n"
    )
    (tmp_path / swarm.REPORT_FILE).write_text(
        "Result: Success\nDuration: 00:01:01,1000000\n"
        "101: Bake - A - 00:00:00.0012000\n102: Mesh - 00:00:02.5000\nNode failure events: 0\n"
    )
    actual = tmp_path / "actual.obj"
    actual.write_text("v 1 1 1")
    job = swarm.Job("abc", "test.terrain", str(tmp_path), state="done", outputs=[str(actual)])
    p = swarm.job_progress(job, log)
    assert p["nodes_built"] == ["101 Bake - A", "102 Mesh"]
    assert p["swarm"]["duration_ms"] == 61100
    assert p["swarm"]["node_ms"] == {"101": 1.2, "102": 2500}
    assert [entry["written"] for entry in p["exports"]] == [False, True]
    assert p["exports"][0]["node"] == 101
    assert len(p["warnings"]) == 1
    assert "missing.png" in p["warnings"][0]


def test_duplicate_labels_do_not_guess_source(tmp_path: Path):
    log = tmp_path / swarm.CONSOLE_FILE
    log.write_text("Gaea Build Swarm 3.0.0.3000\nBuilding terrain...\nExporting Height - output.png...\n")
    (tmp_path / swarm.REPORT_FILE).write_text("101: Height - 00:00:00.1\n102: Height - 00:00:00.2\n")
    job = swarm.Job("abc", "test.terrain", str(tmp_path), state="done")
    assert swarm.job_progress(job, log)["exports"][0]["node"] is None


def test_port_display_label_is_resolved_without_changing_saved_name():
    port = {"Name": "In", "DisplayName": "a", "Type": "PrimaryIn"}
    node = {"Name": "MathX", "Ports": {"$values": [port]}}
    assert graph.find_port(node, "a", "In")["Name"] == "In"
    node["Ports"]["$values"].append({"Name": "Other", "DisplayName": "a", "Type": "In"})
    with pytest.raises(GaeaError):
        graph.find_port(node, "a", "In")


def test_console_header_errors_and_duplicates():
    result = swarm.parse_log("Gaea Build Swarm 3.0.0.3000\nError: Invalid key\nWarning: Check the graph")
    assert result["errors"] == ["Error: Invalid key"]
    assert result["warnings"] == ["Warning: Check the graph"]
    result = swarm.parse_log("Building terrain...\nBuilding terrain...\nBuilding Mountain...")
    assert result["nodes_built"] == ["terrain", "Mountain"]
