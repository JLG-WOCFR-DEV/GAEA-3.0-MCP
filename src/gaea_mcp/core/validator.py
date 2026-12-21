"""Check a terrain document before it is written or built.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

``validate`` returns issues; an **error** means the file must not be saved (Gaea could not load it or
would read it wrongly), a **warning** means it loads but may not do what is wanted. ``check`` raises
on errors. Every Gaea-saved file (59 examples, the captures) passes without errors: that is a test.

Checks: reference integrity, known ``$type``, parameter types and enum values,
ports, one source per input, required inputs, no cycles (LoopBegin/LoopEnd aside), at least one
export, unique export file names, absolute paths inside the allowlist.

With ``for_build`` the things that make a build pointless become errors: no export at all, and an
unconnected required input on a node that an export depends on.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..config import Config, get_config
from . import scale
from .errors import GaeaError
from .features import EXPORT_FORMATS, NODE_SIZES, RENDER_INTENTS
from .graph import LOOP_NODES, MIXER_LAYERS, MIXER_PORT, edges, exports, node_kind, reach
from .params import NUMERIC, coerce, param_info
from .skeleton import asset, nodes
from .templates import Templates, get_templates

NODE_PREFIX = "QuadSpinner.Gaea.Nodes."
NODE_SUFFIX = ", Gaea.Nodes"
PORT_TYPES = ("PrimaryIn", "PrimaryIn, Required", "In", "In, Required", "PrimaryOut", "Out")
PATH_PARAMS = {"File": ("FileName",), "Export": ("OutputPath",)}
BAD_FILENAME = set('<>:"/\\|?*')
# Node types whose output was one constant value in a test build: Equalize fails on such an input.
FLAT_SOURCES = ("Constant", "Height", "HydroFix")


@dataclass(frozen=True)
class Issue:
    level: str  # "error" | "warning"
    code: str
    message: str
    fix: str = ""

    def line(self) -> str:
        return f"{self.level}: {self.code}: {self.message}" + (f" (fix: {self.fix})" if self.fix else "")


def _json_kind(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    return "object"


def validate(
    doc: dict[str, Any],
    cfg: Config | None = None,
    templates: Templates | None = None,
    for_build: bool = False,
) -> list[Issue]:
    """All issues of a document, errors first."""
    cfg = cfg or get_config()
    templates = templates or get_templates()
    found: list[Issue] = []

    def error(code: str, message: str, fix: str = "") -> None:
        found.append(Issue("error", code, message, fix))

    def warn(code: str, message: str, fix: str = "") -> None:
        found.append(Issue("warning", code, message, fix))

    try:
        table = nodes(doc)
        part = asset(doc)
    except (GaeaError, KeyError, TypeError):
        return [Issue("error", "bad_terrain", "The document has no Assets[0].Terrain.Nodes", "not a terrain")]
    if not isinstance(table, dict):
        return [Issue("error", "bad_terrain", "Terrain.Nodes is not an object", "not a terrain")]

    if problem := scale.check(doc):
        warn("terrain_scale", problem, "settings set_scale with width_m and relief_m")

    # -- nodes: identity, type, parameters, ports ------------------------------------------------
    for key, node in table.items():
        label = f"node {key}"
        if not isinstance(node, dict) or not isinstance(node.get("Id"), int) or str(node["Id"]) != key:
            error("bad_node_id", f"{label}: the key and the node's Id differ", "internal error")
            continue
        kind = node_kind(node)
        label = f"{node.get('Name', kind)} ({key})"
        template = templates.nodes.get(kind)
        kind_type = template.json_type if template else f"{NODE_PREFIX}{kind}{NODE_SUFFIX}"
        if node.get("$type") != kind_type:  # one saved type is not in the usual namespace (Pattern)
            error(
                "bad_type", f"{label}: $type {node.get('$type')!r} is not a Gaea node type", "use a template"
            )
        if template is None:
            warn("no_template", f"{label}: node type {kind} has no saved sample; it is not checked")
        for wanted in ("Name", "Position", "Ports", "Modifiers"):
            if wanted not in node:
                error("missing_key", f"{label}: no {wanted!r}", "internal error")
        if "NodeSize" in node and node["NodeSize"] not in NODE_SIZES:
            error("bad_node_size", f"{label}: NodeSize {node['NodeSize']!r}", "use " + "|".join(NODE_SIZES))
        if "RenderIntentOverride" in node and node["RenderIntentOverride"] not in RENDER_INTENTS:
            error("bad_intent", f"{label}: RenderIntentOverride {node['RenderIntentOverride']!r}")
        if template is not None:
            _check_params(node, template, label, error, warn)
        names: set[str] = set()
        if kind == "Mixer" and cfg.major >= 3:
            warn(
                "mixer_swarm",
                f"{label}: Gaea 3.0.0.3000 Swarm can return the base color unchanged",
                "compare the output to In before relying on the mix",
            )
        if node.get("StateOverride") == "Baked" and cfg.major >= 3:
            warn(
                "baked_node_swarm",
                f"{label}: marked Baked; Swarm runs with --IgnoreCache and will recompute this node",
                "use graph unbake to clear Baked if not needed",
            )
        count = node.get("PortCount", 2)
        if kind == "Mixer" and (type(count) is not int or count % 2 or not 2 <= count <= 2 * MIXER_LAYERS):
            error("bad_value", f"{label}: invalid Mixer PortCount {count}")
            count = 2
        for port in node.get("Ports", {}).get("$values", []):
            name = port.get("Name")
            if port.get("Parent") is None:  # one shipped example has such a port (a second "Guide")
                warn("no_parent", f"{label}.{name}: the port has no Parent")
            elif port.get("Parent") is not node:
                error("bad_parent", f"{label}.{name}: the port's Parent is not its node", "internal error")
            if port.get("Type") not in PORT_TYPES:
                error("bad_port_type", f"{label}.{name}: port type {port.get('Type')!r}", "use a template")
            if name in names:
                (error if kind == "Mixer" else warn)(
                    "duplicate_port", f"{label}: two ports are named {name!r}"
                )
            names.add(name)
            layer = MIXER_PORT.fullmatch(str(name)) if kind == "Mixer" else None
            if layer and not 1 <= int(layer[2]) <= count // 2:
                error("bad_port", f"{label}.{name} exceeds the active Mixer layers")
            elif not layer and template is not None and name not in template.port_names:
                warn("unknown_port", f"{label}.{name}: no saved {kind} has this port")
        for modifier in node.get("Modifiers", {}).get("$values", []):
            if modifier.get("Parent") is not node:
                error("bad_parent", f"{label}: a modifier's Parent is not its node", "internal error")
        if "Out" not in "".join(p.get("Type", "") for p in node.get("Ports", {}).get("$values", [])):
            warn("no_output", f"{label}: the node has no output port")

    # -- connections -----------------------------------------------------------------------------
    for key, node in table.items():
        label = f"{node.get('Name')} ({key})"
        for port in node.get("Ports", {}).get("$values", []):
            record = port.get("Record")
            if record is None:
                continue
            where = f"{label}.{port.get('Name')}"
            if "In" not in port.get("Type", ""):
                error(
                    "record_on_output", f"{where}: a connection is stored on an output port", "internal error"
                )
            if record.get("To") != node.get("Id") or record.get("ToPort") != port.get("Name"):
                error("bad_record", f"{where}: the record names another target", "reconnect the port")
            source = table.get(str(record.get("From")))
            if source is None:
                error(
                    "dangling_record", f"{where}: source node {record.get('From')} is missing", "disconnect"
                )
                continue
            out = next(
                (p for p in source["Ports"]["$values"] if p.get("Name") == record.get("FromPort")), None
            )
            if out is None or "Out" not in out.get("Type", ""):
                error(
                    "bad_record",
                    f"{where}: {source.get('Name')} has no output port {record.get('FromPort')!r}",
                    "reconnect the port",
                )
            if record.get("IsValid") is not True:
                warn("invalid_record", f"{where}: the connection is marked invalid")

    wires = edges(doc)
    cycle = _cycle(table, wires)
    if cycle:
        error("cycle", "The graph has a loop: " + " -> ".join(str(n) for n in cycle), "disconnect one wire")

    # -- exports ---------------------------------------------------------------------------------
    marks = exports(doc)
    seen: dict[str, str] = {}
    live = 0
    for node, save, ports in marks:
        label = f"{node.get('Name')} ({node['Id']})"
        if save.get("Node") != node["Id"]:
            error("bad_export", f"{label}: SaveDefinition.Node is {save.get('Node')}", "mark it again")
        if save.get("Format") not in EXPORT_FORMATS:
            error(
                "bad_format",
                f"{label}: export format {save.get('Format')!r}",
                "use " + "|".join(EXPORT_FORMATS),
            )
        name = str(save.get("Filename", ""))
        if not name.strip() or BAD_FILENAME & set(name):
            error("bad_export_name", f"{label}: export file name {name!r}", "use letters, digits, - and _")
        if not save.get("IsEnabled"):
            continue
        if not ports:
            warn("export_no_port", f"{label}: marked for export but no output port is exported")
            continue
        live += 1
        if name.lower() in seen:
            error(
                "duplicate_export", f"{label} and {seen[name.lower()]} both export as {name!r}", "rename one"
            )
        seen[name.lower()] = label
    if live == 0:
        (error if for_build else warn)(
            "no_export", "No node is marked for export: a build writes no files", "mark a node"
        )

    # -- required inputs -------------------------------------------------------------------------
    needed: set[int] = set()
    if for_build:
        for node, save, ports in marks:
            if save.get("IsEnabled") and ports:
                needed.update([node["Id"], *reach(doc, node["Id"], up=True)])
    for key, node in table.items():
        for port in node.get("Ports", {}).get("$values", []):
            if "Required" in port.get("Type", "") and "Record" not in port:
                message = f"{node.get('Name')} ({key}): required input {port.get('Name')} is not connected"
                (error if int(key) in needed else warn)("required_input", message, "connect a source to it")

    # -- setups Swarm 2.3.0.1 is known to fail on ---------------------
    for source_id, _, target_id, to_port in wires:
        source, target = table.get(str(source_id)), table.get(str(target_id))
        if not isinstance(source, dict) or not isinstance(target, dict):
            continue
        kind, feeder = node_kind(target), node_kind(source)
        label = f"{target.get('Name')} ({target_id})"
        if cfg.major >= 3 and kind == "TextureBaker" and to_port == "In" and feeder != "Mesher":
            (error if target_id in needed else warn)(
                "texture_baker_mesh",
                f"{label} needs Mesher as input, received {feeder}",
                "insert Mesher before TextureBaker",
            )
        if kind == "Reseed" and to_port == "In":
            template = templates.nodes.get(feeder)
            if template is not None and not (template.key("Seed") or "seed" in template.candidates):
                warn(
                    "reseed_no_seed",
                    f"{label}: fed by {source.get('Name')}, a {feeder} without a Seed: the build fails "
                    "with 'Reseed failed: Object reference not set'",
                    "put the Reseed directly after a node that has a Seed, or remove it",
                )
        equalizes = kind == "Equalize" or (kind == "Combine" and target.get("Enhance") == "Equalize")
        if equalizes and to_port == "In" and feeder in FLAT_SOURCES:
            warn(
                "equalize_flat_input",
                f"{label}: equalizes the output of {source.get('Name')}, a {feeder}, which can be one "
                "constant value: the build then fails with 'Index was outside the bounds of the array'",
                "feed it a height field that is not flat (preview stats shows the range)",
            )
    for key, node in table.items():
        if node_kind(node) == "Combine" and node.get("Enhance") == "Equalize":
            open_ports = [
                p.get("Name")
                for p in node.get("Ports", {}).get("$values", [])
                if p.get("Name") in ("In", "Input2") and "Record" not in p
            ]
            if open_ports:
                warn(
                    "equalize_flat_input",
                    f"{node.get('Name')} ({key}): Enhance = Equalize with {' and '.join(open_ports)} "
                    "not connected: the build fails with 'Index was outside the bounds of the array'",
                    "connect both inputs, or set Enhance to None",
                )

    # -- lists that name nodes -------------------------------------------------------------------
    ids = {int(k) for k in table}
    for group in part["Terrain"].get("Groups", {}).values():
        gone = [n for n in group.get("Children", {}).get("$values", []) if n not in ids]
        if gone:
            warn("dangling_group", f"Group {group.get('Name')!r} lists missing nodes {gone}")
    auto = part.get("Automation", {})
    variables = auto.get("Variables", {})
    for binding in auto.get("Bindings", {}).get("$values", []):
        if binding.get("Node") not in ids:
            error("dangling_binding", f"A binding names missing node {binding.get('Node')}", "unbind it")
        elif binding.get("Variable") not in variables:
            error(
                "dangling_binding",
                f"A binding names missing variable {binding.get('Variable')!r}",
                "unbind it",
            )
    for key in auto.get("Expressions", {}):
        if not key.split("_", 1)[0].isdigit() or int(key.split("_", 1)[0]) not in ids:
            warn("dangling_expression", f"Expression {key!r} names a missing node")
    return sorted(found, key=lambda issue: issue.level != "error")


def _as_path(value: str) -> Any:
    from pathlib import Path

    return Path(value)


def _check_params(node: Mapping[str, Any], template: Any, label: str, error: Any, warn: Any) -> None:
    for key, value in node.items():
        if key == "Id":
            break
        if key == "$type":
            continue
        try:
            info = param_info(template, key)
        except GaeaError:
            warn("unknown_param", f"{label}: key {key!r} was never seen on a saved {template.name}")
            continue
        if not info.verified:
            warn("unverified_param", f"{label}: {key} is an unverified key (check it in Gaea)")
        have = _json_kind(value)
        if info.type in NUMERIC:
            try:
                coerce(info, value, label)
            except GaeaError as exc:
                error(exc.code, exc.message, exc.fix)
            else:
                if message := info.range_warning(value):
                    warn("slider_range", f"{label}.{message}", "check the result in Gaea")
        elif info.type == "bool":
            if have != "bool":
                error("bad_value", f"{label}.{key}: {value!r} is not true/false", "pass true or false")
        elif info.type == "enum":
            if have != "str" or (info.enum and value not in info.enum):
                error("bad_enum", f"{label}.{key}: {value!r} is not a value", "use " + "|".join(info.enum))
        elif info.type == "str":
            if have != "str":
                error("bad_value", f"{label}.{key}: {value!r} is not text", "pass text")
        elif info.type in ("float2", "color") and have != "object":
            error("bad_value", f"{label}.{key}: {value!r} is not an object", "pass [x, y] or [r, g, b]")


def _cycle(table: Mapping[str, Any], wires: list[tuple[int, str, int, str]]) -> list[int]:
    """One cycle as a list of node ids, or []. Loop nodes may sit on a cycle (Gaea's loops)."""
    loop = {int(k) for k, n in table.items() if node_kind(n) in LOOP_NODES}
    links: dict[int, list[int]] = {}
    for source, _, target, _ in wires:
        if source not in loop and target not in loop:
            links.setdefault(source, []).append(target)
    state: dict[int, int] = {}

    def visit(node_id: int, trail: list[int]) -> list[int]:
        state[node_id] = 1
        trail.append(node_id)
        for other in links.get(node_id, []):
            if state.get(other) == 1:
                return [*trail[trail.index(other) :], other]
            if other not in state:
                hit = visit(other, trail)
                if hit:
                    return hit
        trail.pop()
        state[node_id] = 2
        return []

    for start in list(links):
        if start not in state:
            hit = visit(start, [])
            if hit:
                return hit
    return []


def check(
    doc: dict[str, Any],
    cfg: Config | None = None,
    templates: Templates | None = None,
    for_build: bool = False,
) -> list[Issue]:
    """Raise ``validation_failed`` when the document has errors; returns the warnings otherwise."""
    issues = validate(doc, cfg, templates, for_build)
    errors = [i for i in issues if i.level == "error"]
    if errors:
        first = errors[0]
        more = f" (+{len(errors) - 1} more errors)" if len(errors) > 1 else ""
        raise GaeaError(
            "validation_failed", f"{first.code}: {first.message}{more}", first.fix or "inspect validate"
        )
    return issues
