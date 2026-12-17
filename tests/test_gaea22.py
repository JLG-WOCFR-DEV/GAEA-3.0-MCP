"""Gaea MCP 2.2 features: homonym params, 15-layer Mixer, graph ops and portable macros."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from gaea_mcp import setup
from gaea_mcp.core import features as ft
from gaea_mcp.core import graph, graph_ops, validator
from gaea_mcp.core.catalog import Node, Param
from gaea_mcp.core.errors import GaeaError
from gaea_mcp.core.params import param_info
from gaea_mcp.core.skeleton import asset, new_terrain, nodes
from gaea_mcp.core.templates import get_templates, templates_from_data
from gaea_mcp.tools import catalog, files, macros


@pytest.fixture
def g3_templates():
    schema = setup.load_g3_schema()
    erosion_params = [
        Param("Duration", "float", "", ""),
        Param("Downcutting", "float", "", ""),
        Param("Discharge Angle", "float", "", ""),
    ]
    cat = SimpleNamespace(
        nodes={
            "Mountain": SimpleNamespace(params=[]),
            "Erosion2": SimpleNamespace(params=erosion_params),
            "Render": SimpleNamespace(params=[Param("GI Ray Quality", "int", "", "")]),
            "Mixer": SimpleNamespace(params=[]),
            "TriplanarDisplacement": SimpleNamespace(params=[]),
        }
    )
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
        schema,
        cat,
        make={"Mountain", "Erosion2", "Render", "Mixer", "TriplanarDisplacement"},
    )
    return templates_from_data(data, unmapped)


def test_triplanar_alias_and_render_label(g3_templates):
    assert graph.lookup_template(g3_templates, "TriplanarDisplace").name == "TriplanarDisplacement"
    render = g3_templates.node("Render")
    assert set(render.ambiguous["girayquality"]) == {"Quality", "GITraceQuality"}


def test_ambiguous_param_disambiguation(g3_templates, monkeypatch):
    erosion = g3_templates.node("Erosion2")
    assert erosion.ambiguous
    label, choices = next(iter(erosion.ambiguous.items()))
    assert len(choices) >= 2
    with pytest.raises(GaeaError) as exc:
        param_info(erosion, label)
    assert exc.value.code == "ambiguous_param"
    for key in choices:
        assert key in exc.value.fix
        assert param_info(erosion, key).key == key

    monkeypatch.setattr(catalog, "get_templates", lambda: g3_templates)
    gui_label = erosion.params[choices[0]].get("gui") or erosion.params[choices[0]].get("label")
    desc = catalog._node_json(Node("Erosion2", "", (Param(gui_label, "float", "", ""),)))
    assert desc["params"][0]["choose_key"] == list(choices)
    assert set(desc["params"][0]["options"]) == set(choices)


def test_mixer_15_layers_and_validation(g3_templates, monkeypatch):
    doc = new_terrain()
    mixer_tpl = g3_templates.node("Mixer")
    mixer, warnings = graph.create_node(doc, mixer_tpl, None)
    assert not warnings
    assert mixer["PortCount"] == 2
    assert graph.mixer_layers(mixer) == 1

    # Grow all the way to layer 15 without duplicate ports
    graph.set_params(
        mixer,
        mixer_tpl,
        {
            "Layer15": {
                "BlendMode": "Overlay",
                "Mask": "Slope",
                "IsVisible": False,
                "IsSimplified": True,
                "Order": 14,
            }
        },
    )
    assert mixer["PortCount"] == 30
    assert graph.mixer_layers(mixer) == 15
    port_names = [p["Name"] for p in mixer["Ports"]["$values"]]
    assert len(port_names) == len(set(port_names))
    assert {"Layer15", "Mask15", "MaskOut15"} <= set(port_names)
    assert mixer["Layer15"]["BlendMode"] == "Overlay"
    assert mixer["Layer15"]["IsVisible"] is False
    assert mixer["Layer15"]["IsSimplified"] is True

    # Invalid Mixer mutations raise clean GaeaErrors
    with pytest.raises(GaeaError) as e_pc:
        graph.set_params(mixer, mixer_tpl, {"PortCount": 4})
    assert e_pc.value.code == "bad_value"
    with pytest.raises(GaeaError) as e_ord:
        graph.set_mixer_layer(mixer, 2, {"Order": 15})
    assert e_ord.value.code == "bad_value"
    with pytest.raises(GaeaError) as e_port:
        graph.grow_port(mixer, "Layer16")
    assert e_port.value.code == "too_many_layers"

    # Validator warns about Swarm 3 Mixer bug and catches out-of-range ports / bad PortCount
    issues = validator.validate(doc, SimpleNamespace(major=3), g3_templates)
    assert any(i.code == "mixer_swarm" and i.level == "warning" for i in issues)

    mixer["PortCount"] = 4
    issues = validator.validate(doc, SimpleNamespace(major=3), g3_templates)
    assert any(i.code == "bad_port" and i.level == "error" for i in issues)

    mixer["PortCount"] = 3
    issues = validator.validate(doc, SimpleNamespace(major=3), g3_templates)
    assert any(i.code == "bad_value" and i.level == "error" for i in issues)

    # Catalog exposes Mixer layer metadata
    monkeypatch.setattr(catalog, "get_templates", lambda: g3_templates)
    desc = catalog._node_json(Node("Mixer", "", ()))
    assert desc["layers"]["count_max"] == 15
    assert "Overlay" in desc["layers"]["blend_modes"]


def test_graph_ops_tabs_position_copy_and_preview():
    templates = get_templates()
    doc = new_terrain()
    m_tpl = graph.lookup_template(templates, "Mountain")
    a, _ = graph.create_node(doc, m_tpl, {"Scale": 0.4}, name="M1")
    b, _ = graph.create_node(doc, m_tpl, {"Scale": 0.9}, name="M2")

    # Tabs
    assert "tab 'Extra'" in graph_ops.name_tab(doc, "Extra")
    assert "tab 'Detail'" in graph_ops.name_tab(doc, "Detail", ref="Extra")
    assert "moved 1 nodes" in graph_ops.move_to_tab(doc, [b["Id"]], "Detail")
    lines = graph_ops.tab_lines(doc)
    assert any("Detail | nodes" in line and str(b["Id"]) in line for line in lines)

    # Grouped node cannot be moved across tabs
    ft.add_group(doc, "G", [a["Id"]])
    with pytest.raises(GaeaError) as exc:
        graph_ops.move_to_tab(doc, [a["Id"]], "Detail")
    assert exc.value.code == "grouped_node"

    # Position
    graph_ops.position_node(a, [25100.5, 25200.25])
    assert a["Position"]["X"] == pytest.approx(25100.5)
    with pytest.raises(GaeaError):
        graph_ops.position_node(a, [float("nan"), 0.0])

    # Copy properties
    graph_ops.copy_properties(a, b)
    assert b["Scale"] == a["Scale"]
    with pytest.raises(GaeaError):
        graph_ops.copy_properties(a, a)

    # Preview lock & underlay + cleanup on remove_node
    graph_ops.preview(doc, a["Id"], "lock_preview", True)
    graph_ops.preview(doc, a["Id"], "set_underlay", True)
    assert asset(doc)["State"]["LockedNode"] == a["Id"]
    assert asset(doc)["State"]["UnderlayNode"] == a["Id"]
    graph.remove_node(doc, a["Id"])
    assert "LockedNode" not in asset(doc)["State"]
    assert "UnderlayNode" not in asset(doc)["State"]


def test_portable_macro_capture_insert_and_inspect(fresh_home):
    templates = get_templates()
    doc = new_terrain()
    m_tpl = graph.lookup_template(templates, "Mountain")
    i_tpl = graph.lookup_template(templates, "Flip")
    m, _ = graph.create_node(doc, m_tpl, None, name="Peak")
    inv, _ = graph.create_node(doc, i_tpl, None, name="Flip")
    graph.connect(doc, m["Id"], inv["Id"])

    saved = macros.capture(doc, "flip_it", [inv["Id"]], None)
    assert saved.is_file()
    assert saved.name == "flip_it.graph.json"

    # Inspect portable macro
    inspected = json.loads(files.inspect_macro(str(saved)))
    assert inspected["kind"] == "graph"
    assert inspected["name"] == "flip_it"
    assert inspected["output"] == [f"n{inv['Id']}", "Out"]

    # Insert back onto Mountain -> gets fresh node ID and deduplicated name
    before = set(nodes(doc))
    warnings: list[str] = []
    msg = macros.insert(doc, "flip_it", m["Id"], None, None, None, warnings)
    assert not warnings
    assert "inserted 'flip_it'" in msg
    after = set(nodes(doc))
    new_ids = after - before
    assert len(new_ids) == 1
    new_node = nodes(doc)[next(iter(new_ids))]
    assert new_node["Name"] == "Flip 2"


def test_native_macro_inspection_and_validation(fresh_home, tmp_path: Path):
    good = tmp_path / "good.macro"
    with zipfile.ZipFile(good, "w") as zf:
        zf.writestr(
            "metadata.json",
            json.dumps(
                {
                    "Id": "abc-123",
                    "Name": "Good Macro",
                    "GaeaVersion": "3.0.0.3000",
                    "DependentMacros": ["dep-999"],
                }
            ),
        )
        zf.writestr("data.bin", b"\x01\x02\x03")

    info = json.loads(files.inspect_macro(str(good)))
    assert info["kind"] == "native"
    assert info["id"] == "abc-123"
    assert info["missing_dependencies"] == ["dep-999"]
    assert "note" not in info

    # Bad native macro (missing data.bin) cannot be installed
    bad = tmp_path / "bad.macro"
    with zipfile.ZipFile(bad, "w") as zf:
        zf.writestr("metadata.json", json.dumps({"Id": "x", "Name": "No Data"}))
    bad_info = json.loads(files.inspect_macro(str(bad)))
    assert "data.bin" in bad_info["note"]
    with pytest.raises(GaeaError) as exc:
        files.install_macro(str(bad))
    assert exc.value.code == "bad_macro"
