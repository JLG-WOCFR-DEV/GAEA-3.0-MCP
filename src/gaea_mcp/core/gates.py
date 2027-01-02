"""Two-gate lookdev graph automation (``MacroGate`` + ``ErosionGate``).

Inserts cache-friendly ``Gate`` nodes around the heavy simulation block (erosion, thermal,
rivers, snow, etc.) so upstream blockout and erosion can be baked once in Gaea 3 and reused
across rapid downstream mask/color lookdev iterations with ``use_cache=true``.
"""

from __future__ import annotations

from typing import Any

from . import graph as g
from . import views
from .errors import GaeaError
from .skeleton import nodes

SIM_KINDS = frozenset(
    {
        "Erosion",
        "Erosion2",
        "Thermal",
        "Thermal2",
        "Rivers",
        "SRivers",
        "Wizard",
        "Snow",
        "Snowfield",
        "Glaciation",
        "Dunes",
        "Lake",
        "Sea",
        "Anastomosis",
        "Debris",
        "Sediments",
        "Rockfield",
    }
)
GATE_KINDS = frozenset({"Gate", "Chokepoint"})


def _primary_in_source(doc: dict[str, Any], node: dict[str, Any]) -> dict[str, Any] | None:
    try:
        in_name = g.primary_port(node, "In")
    except GaeaError:
        return None
    port = next((p for p in node["Ports"]["$values"] if p.get("Name") == in_name), None)
    if port is None or "Record" not in port:
        return None
    rec = port["Record"]
    return nodes(doc).get(str(rec.get("From")))


def insert_lookdev_gates(doc: dict[str, Any], templates: Any) -> tuple[list[str], list[str]]:
    """Insert ``MacroGate`` before and ``ErosionGate`` after the simulation block in ``doc``.

    Args:
        doc: Mutable parsed ``.terrain`` document.
        templates: Loaded Gaea node templates catalog.

    Returns:
        Tuple of ``(action_lines, warnings)`` describing nodes inserted or already present.

    Raises:
        GaeaError: If the graph contains no simulation/erosion nodes to gate.
    """
    table = nodes(doc)
    ordered = [table[str(nid)] for nid in views.flow_order(doc) if str(nid) in table]
    sim_nodes = [n for n in ordered if g.node_kind(n) in SIM_KINDS]
    if not sim_nodes:
        raise GaeaError(
            "no_simulation_nodes",
            "Graph has no erosion/simulation nodes to gate",
            "add Erosion2/Thermal first or use insert_chokepoint",
        )

    gate_tpl = g.lookup_template(templates, "Gate")
    actions: list[str] = []
    warnings: list[str] = []

    # Boundary 1: MacroGate immediately before the first simulation node fed by a non-sim upstream node.
    macro_done = False
    for sim_node in sim_nodes:
        src = _primary_in_source(doc, sim_node)
        if src is None:
            continue
        src_kind = g.node_kind(src)
        if src_kind in SIM_KINDS:
            continue
        if src_kind in GATE_KINDS:
            actions.append(f"MacroGate already present: {views.label(src)} -> {views.label(sim_node)}")
            macro_done = True
            break
        new_gate, w = g.insert_between(doc, src["Id"], sim_node["Id"], gate_tpl, name="MacroGate")
        warnings.extend(w)
        actions.append(
            f"inserted MacroGate ({new_gate['Id']}) between {views.label(src)} and {views.label(sim_node)}"
        )
        macro_done = True
        break
    if not macro_done:
        warnings.append("no non-simulation upstream wire found for MacroGate")

    # Boundary 2: ErosionGate after the last simulation node feeding downstream non-sim consumers.
    erosion_done = False
    for sim_node in reversed(sim_nodes):
        try:
            out_port = g.primary_port(sim_node, "Out")
        except GaeaError:
            continue
        consumers: list[tuple[dict[str, Any], dict[str, Any]]] = []
        existing_gate: dict[str, Any] | None = None
        for other in nodes(doc).values():
            if other["Id"] == sim_node["Id"]:
                continue
            for port in other["Ports"]["$values"]:
                rec = port.get("Record")
                if rec and rec.get("From") == sim_node["Id"] and rec.get("FromPort") == out_port:
                    other_kind = g.node_kind(other)
                    if other_kind in GATE_KINDS:
                        existing_gate = other
                    elif other_kind not in SIM_KINDS:
                        consumers.append((other, port))
        if existing_gate is not None:
            actions.append(f"ErosionGate already present: {views.label(existing_gate)}")
            erosion_done = True
            break
        if not consumers:
            continue
        gate, w = g.create_node(doc, gate_tpl, name="ErosionGate")
        warnings.extend(w)
        spot = sim_node.get("Position") or {"X": g.ORIGIN[0], "Y": g.ORIGIN[1]}
        gate["Position"] = {"X": g.f32(spot.get("X", 0.0) + g.X_STEP), "Y": g.f32(spot.get("Y", 0.0))}
        gate_in = g.primary_port(gate, "In")
        gate_out = g.primary_port(gate, "Out")
        g.connect(doc, sim_node["Id"], gate["Id"], out_port, gate_in)
        rewired = 0
        for consumer, port in consumers:
            if consumer["Id"] == gate["Id"]:
                continue
            port["Record"]["From"] = gate["Id"]
            port["Record"]["FromPort"] = gate_out
            rewired += 1
        actions.append(
            f"inserted ErosionGate ({gate['Id']}) after {views.label(sim_node)} "
            f"(rewired {rewired} downstream consumer(s))"
        )
        erosion_done = True
        break
    if not erosion_done:
        warnings.append("no downstream non-simulation consumer found for ErosionGate")

    return actions, warnings
